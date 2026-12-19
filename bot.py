import asyncio
import logging
import os
import signal
import subprocess
import json
import shutil
import re
import uuid
import time
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv
from video_utils import normalize_video
from telegram import Update
from telegram.ext import (
    Application, CommandHandler, MessageHandler, ContextTypes, filters
)

load_dotenv()
TOKEN = os.getenv("BOT_TOKEN", "").strip()
ADMIN_ID = int(os.getenv("ADMIN_ID", "0"))
RTMP_BASE = "rtmp://a.rtmp.youtube.com/live2"
DATA = Path(os.getenv("DATA_DIR", "data")).expanduser()
DATA.mkdir(parents=True, exist_ok=True)
VIDEO = DATA / "live_video"
THUMB = DATA / "thumbnail"
KEY_FILE = DATA / ".stream_key"
PID_FILE = DATA / "ffmpeg.pid"
LOG_FILE = DATA / "ffmpeg.log"
YT_CLIENT_FILE = Path(os.getenv("YOUTUBE_CREDENTIALS_FILE", "credentials.json")).expanduser()
YT_TOKEN_FILE = DATA / "youtube_token.json"
YT_TOKEN_SOURCE = Path(os.getenv("YOUTUBE_TOKEN_FILE", "")).expanduser() if os.getenv("YOUTUBE_TOKEN_FILE") else None
if YT_TOKEN_SOURCE and YT_TOKEN_SOURCE.is_file() and not YT_TOKEN_FILE.exists():
    shutil.copy2(YT_TOKEN_SOURCE, YT_TOKEN_FILE)
    try:
        YT_TOKEN_FILE.chmod(0o600)
    except OSError:
        pass
BROADCAST_FILE = DATA / "broadcast.json"
URL_FILE = DATA / "source_live_url.txt"
META_FILE = DATA / "youtube_metadata.json"
PLAYLIST_FILE = DATA / "playlist.json"
# Large uploads use the Local Bot API Server bundled in the Render Docker image.
LOCAL_BOT_API = os.getenv("LOCAL_BOT_API", "0").strip().lower() in {"1", "true", "yes"}
TELEGRAM_API_BASE_URL = os.getenv("TELEGRAM_API_BASE_URL", "http://127.0.0.1:8081/bot").strip()
TELEGRAM_FILE_BASE_URL = os.getenv("TELEGRAM_FILE_BASE_URL", "http://127.0.0.1:8081/file/bot").strip()
MAX_VIDEO_MB = 2000 if LOCAL_BOT_API else 20

logging.basicConfig(
    format="%(asctime)s | %(levelname)s | %(message)s",
    level=logging.INFO
)
log = logging.getLogger("dharmu-live")
ffmpeg_process = None
playlist_task = None
playlist_stop_event = None


def admin_only(update: Update) -> bool:
    return bool(update.effective_user and update.effective_user.id == ADMIN_ID)


async def deny(update: Update):
    if update.message:
        await update.message.reply_text("⛔ यह बॉट केवल Admin के लिए है।")


def get_key():
    return KEY_FILE.read_text().strip() if KEY_FILE.exists() else ""


def ffmpeg_executable():
    """Resolve FFmpeg from PATH and fail with a useful error."""
    executable = shutil.which("ffmpeg")
    if not executable:
        raise RuntimeError("FFmpeg नहीं मिला। Render Docker image में FFmpeg install होना चाहिए।")
    return executable


def ffmpeg_log_tail(limit=2500):
    try:
        return LOG_FILE.read_text(errors="replace")[-limit:].strip() if LOG_FILE.exists() else "(ffmpeg.log अभी बना ही नहीं)"
    except Exception as exc:
        return f"Log पढ़ने में समस्या: {exc}"


def get_metadata():
    defaults = {
        "title": "DHARMU LIVE",
        "description": "Welcome to DHARMU LIVE!",
        "tags": ["DHARMU", "LIVE", "YouTube Live"]
    }
    if META_FILE.exists():
        try:
            saved = json.loads(META_FILE.read_text())
            defaults.update(saved)
        except Exception:
            log.exception("Metadata file could not be read")
    return defaults


def save_metadata(meta):
    META_FILE.write_text(json.dumps(meta, ensure_ascii=False, indent=2))
    try:
        META_FILE.chmod(0o600)
    except OSError:
        pass


def parse_tags(raw):
    # YouTube video tags are comma-separated keywords; hashtags belong in description.
    items = [x.strip().lstrip("#") for x in raw.split(",") if x.strip()]
    clean = []
    for item in items:
        if item not in clean:
            clean.append(item[:100])
    # YouTube's total tag character budget is 500 characters.
    while clean and len(",".join(clean)) > 500:
        clean.pop()
    return clean


def is_running():
    global ffmpeg_process, playlist_task
    if playlist_task and not playlist_task.done():
        return True
    if ffmpeg_process and ffmpeg_process.poll() is None:
        return True
    if PID_FILE.exists():
        try:
            os.kill(int(PID_FILE.read_text().strip()), 0)
            return True
        except Exception:
            PID_FILE.unlink(missing_ok=True)
    return False


def get_playlist():
    try:
        items = json.loads(PLAYLIST_FILE.read_text(encoding="utf-8")) if PLAYLIST_FILE.exists() else []
        resolved = []
        for item in items:
            path = Path(str(item))
            # Old playlist entries are relative (data/video.mp4). Prefer the mounted disk.
            if not path.is_absolute():
                mounted_path = DATA / path.name
                path = mounted_path if mounted_path.is_file() else path
            if path.is_file():
                resolved.append(str(path.resolve()))
        return resolved
    except Exception:
        log.exception("Playlist file could not be read")
        return []


def save_playlist(items):
    PLAYLIST_FILE.write_text(json.dumps(items, ensure_ascii=False, indent=2))


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    await update.message.reply_text(
        "🎥 DHARMU YOUTUBE LIVE BOT\n\n"
        "30-40 वीडियो भेजें (Video या Document के रूप में); वे Playlist में जुड़ेंगे।\n"
        "/setkey - YouTube Stream Key सेट करें\n"
        "/startlive - Playlist Live शुरू करें\n"
        "/playlist - Playlist देखें\n"
        "/clearplaylist - Playlist खाली करें\n"
        "/startpublic - YouTube पर Public Live शुरू करें\n"
        "/starturl - अनुमति वाले YouTube Live URL को रीस्ट्रीम करें\n"
        "/settitle - YouTube Title सेट करें\n"
        "/setdescription - Description + Hashtags सेट करें\n"
        "/settags - Search Tags सेट करें\n"
        "/metadata - सेव Title/Description/Tags देखें\n"
        "Thumbnail: सीधे Telegram में Photo भेजें\n"
        "/youtubehelp - Public Live API सेटअप\n"
        "/stoplive - लाइव बंद करें\n"
        "/status - स्ट्रीम की स्थिति\n"
        "/help - मदद\n\n"
        f"वीडियो सीमा: {MAX_VIDEO_MB} MB (2 GB के लिए Local Bot API Server जरूरी)।\n"
        "Title/Description/Tags/Thumbnail का auto-apply /startpublic mode में होता है।"
    )


async def help_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    await update.message.reply_text(
        "1) YouTube Studio में Create > Go Live खोलें और Stream Key कॉपी करें।\n"
        "2) बॉट में /setkey भेजें; अगला मैसेज Stream Key होगा।\n"
        f"3) वीडियो भेजें। इस मोड की अधिकतम डाउनलोड सीमा {MAX_VIDEO_MB} MB है।\n"
        "4) /startlive भेजें। Playlist के वीडियो क्रम से चलेंगे और आखिरी के बाद पहला फिर शुरू होगा।\n"
        "5) बंद करने के लिए /stoplive।\n\n"
        "Public Live metadata: /settitle, /setdescription, /settags; /metadata से देखें।\n"
        "Thumbnail के लिए Telegram Photo भेजें। ये metadata/thumbnail /startpublic में लागू होते हैं।\n"
        "2 GB तक की फाइल के लिए Local Bot API Server चालू होना चाहिए; Render deployment में यह Docker से शुरू होता है।\n"
        "Stream Key किसी और को न दें।\n\n"
        "URL Restream: /starturl भेजें, फिर अधिकृत YouTube Live URL भेजें और /starturl दोबारा चलाएँ।\n"
        "यह सुविधा yt-dlp + FFmpeg और YouTube OAuth API पर निर्भर है; हर लाइव URL समर्थित नहीं होता।"
    )


async def setkey(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    context.user_data["awaiting_key"] = True
    await update.message.reply_text(
        "अब अपना YouTube Stream Key इसी निजी चैट में भेजें। "
        "यह इसी डिवाइस के data/.stream_key में सेव होगा। इसे किसी से साझा न करें।"
    )


async def handle_text(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return
    message_text = (update.message.text or "").strip()

    if context.user_data.pop("awaiting_source_url", False):
        if not (message_text.startswith("https://") or message_text.startswith("http://")) or ("youtube.com/" not in message_text and "youtu.be/" not in message_text):
            await update.message.reply_text("❌ सही YouTube Live URL भेजें। /starturl फिर चलाएँ।")
            return
        URL_FILE.write_text(message_text)
        try:
            URL_FILE.chmod(0o600)
        except OSError:
            pass
        await update.message.reply_text("✅ Source URL सेव हो गया। अब /starturl फिर भेजें, स्ट्रीम शुरू होगी।")
        return

    if context.user_data.pop("awaiting_key", False):
        key = message_text
        if not key or len(key) > 200:
            await update.message.reply_text("❌ Stream Key सही नहीं लग रही। /setkey फिर भेजें।")
            return
        KEY_FILE.write_text(key)
        try:
            KEY_FILE.chmod(0o600)
        except Exception:
            pass
        await update.message.reply_text("✅ Stream Key सेव हो गई।")
        return

    field = context.user_data.pop("awaiting_metadata", None)
    if field:
        meta = get_metadata()
        if field == "title":
            if not message_text or len(message_text) > 100:
                await update.message.reply_text("❌ Title 1 से 100 characters का रखें। फिर /settitle भेजें।")
                return
            meta["title"] = message_text
            save_metadata(meta)
            await update.message.reply_text("✅ YouTube Live Title सेव हो गया।")
        elif field == "description":
            if len(message_text) > 5000:
                await update.message.reply_text("❌ Description बहुत लंबा है। 5000 characters के अंदर रखें।")
                return
            meta["description"] = message_text
            save_metadata(meta)
            await update.message.reply_text("✅ Description और Hashtags सेव हो गए।")
        elif field == "tags":
            tags = parse_tags(message_text)
            if not tags:
                await update.message.reply_text("❌ कम से कम एक tag लिखें, जैसे: Free Fire, Gaming, DHARMU")
                return
            meta["tags"] = tags
            save_metadata(meta)
            await update.message.reply_text("✅ Search Tags सेव हो गए।")
        return


async def receive_media(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    msg = update.message
    media = msg.video or msg.document
    if not media:
        return
    file_name = getattr(media, "file_name", None) or "uploaded_video.mp4"
    suffix = Path(file_name).suffix.lower()
    if suffix not in {".mp4", ".mkv", ".mov", ".webm", ".avi", ".m4v"}:
        return await msg.reply_text("❌ MP4/MKV/MOV/WEBM वीडियो भेजें।")
    if media.file_size and media.file_size > MAX_VIDEO_MB * 1024 * 1024:
        return await msg.reply_text(f"❌ यह फाइल {MAX_VIDEO_MB} MB सीमा से बड़ी है।")
    playlist = get_playlist()
    if len(playlist) >= 40:
        return await msg.reply_text("❌ अधिकतम 40 वीडियो। नई Playlist के लिए /clearplaylist करें।")

    safe_stem = re.sub(r"[^A-Za-z0-9._-]+", "_", Path(file_name).stem)[:50] or "video"
    unique = uuid.uuid4().hex[:8]
    target = DATA / f"video_{len(playlist)+1:02d}_{unique}_{safe_stem}.mp4"
    raw_target = DATA / f".upload_{unique}{suffix}"
    temp_target = DATA / f".normalized_{unique}.mp4"
    await msg.reply_text("⏳ वीडियो डाउनलोड हो रहा है...")
    try:
        tg_file = await context.bot.get_file(media.file_id)
        await tg_file.download_to_drive(custom_path=str(raw_target))
        await msg.reply_text("🔄 वीडियो को stable 720p/30fps format में तैयार किया जा रहा है...")
        await asyncio.to_thread(normalize_video, raw_target, temp_target)
        temp_target.replace(target)
        raw_target.unlink(missing_ok=True)
        playlist.append(str(target.resolve()))
        save_playlist(playlist)
        await msg.reply_text(
            f"✅ Playlist में जुड़ गया: {len(playlist)}/40\n{Path(file_name).name}\n"
            "और वीडियो भेजें; पूरा होने पर /startlive करें।"
        )
    except Exception as e:
        raw_target.unlink(missing_ok=True)
        temp_target.unlink(missing_ok=True)
        target.unlink(missing_ok=True)
        log.exception("Video download/normalization failed")
        await msg.reply_text("❌ वीडियो तैयार नहीं हुआ: " + str(e)[:350])


async def receive_photo(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    photo = update.message.photo[-1]
    tg_file = await context.bot.get_file(photo.file_id)
    saved_thumb = THUMB.with_suffix(".jpg")
    await tg_file.download_to_drive(custom_path=str(saved_thumb))
    if BROADCAST_FILE.exists():
        try:
            from googleapiclient.http import MediaFileUpload
            info = json.loads(BROADCAST_FILE.read_text())
            youtube_service().thumbnails().set(
                videoId=info["broadcast_id"],
                media_body=MediaFileUpload(str(saved_thumb), mimetype="image/jpeg")
            ).execute()
            await update.message.reply_text("✅ Thumbnail YouTube Live पर अपलोड हो गया।")
            return
        except Exception as e:
            log.exception("Thumbnail upload failed")
            await update.message.reply_text("⚠️ Thumbnail लोकल सेव है, लेकिन YouTube upload नहीं हुआ: " + str(e)[:350])
            return
    await update.message.reply_text(
        "✅ Thumbnail सेव हो गया। अब /startpublic चलाएँ; बॉट इसे Public Live पर अपलोड करने की कोशिश करेगा।"
    )



def youtube_service():
    if not YT_TOKEN_FILE.exists():
        raise RuntimeError("OAuth सेटअप नहीं है। पहले python setup_youtube_auth.py चलाएँ।")
    from google.oauth2.credentials import Credentials
    from google.auth.transport.requests import Request
    from googleapiclient.discovery import build
    scopes = ["https://www.googleapis.com/auth/youtube"]
    creds = Credentials.from_authorized_user_file(str(YT_TOKEN_FILE), scopes)
    if creds.expired and creds.refresh_token:
        creds.refresh(Request())
        YT_TOKEN_FILE.write_text(creds.to_json())
        try:
            YT_TOKEN_FILE.chmod(0o600)
        except OSError:
            pass
    if not creds.valid:
        raise RuntimeError("OAuth token अमान्य है; setup_youtube_auth.py दोबारा चलाएँ।")
    return build("youtube", "v3", credentials=creds, cache_discovery=False)


def launch_ffmpeg(video: Path, output_url: str):
    global ffmpeg_process
    cmd = [
        ffmpeg_executable(), "-hide_banner", "-loglevel", "warning",
        "-re", "-stream_loop", "-1", "-i", str(video),
        "-map", "0:v:0", "-map", "0:a:0?",
        "-c:v", "libx264", "-preset", "veryfast",
        "-tune", "zerolatency", "-pix_fmt", "yuv420p",
        "-r", "30", "-g", "60", "-b:v", "2500k",
        "-maxrate", "2500k", "-bufsize", "5000k",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100",
        "-f", "flv", output_url
    ]
    log_handle = open(LOG_FILE, "ab")
    ffmpeg_process = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=log_handle,
        stderr=log_handle, start_new_session=True
    )
    PID_FILE.write_text(str(ffmpeg_process.pid))
    return ffmpeg_process



async def run_playlist(output_url: str, videos: list[str]):
    """Stream the normalized playlist and retry temporary FFmpeg/network exits."""
    global ffmpeg_process, playlist_stop_event
    playlist_stop_event = asyncio.Event()
    concat_file = DATA / "playlist_concat.txt"
    lines = []
    for item in videos:
        path_text = str(Path(item).resolve()).replace("'", "'\\''")
        lines.append("file '" + path_text + "'")
    concat_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
    cmd = [
        ffmpeg_executable(), "-hide_banner", "-loglevel", "warning",
        "-fflags", "+genpts", "-stream_loop", "-1", "-re", "-f", "concat", "-safe", "0",
        "-i", str(concat_file),
        "-map", "0:v:0", "-map", "0:a:0",
        # Normalize again during output so concat timestamp edges cannot break RTMP.
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-pix_fmt", "yuv420p", "-r", "30", "-g", "60", "-keyint_min", "60",
        "-sc_threshold", "0", "-b:v", "2500k", "-maxrate", "2500k", "-bufsize", "5000k",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        "-af", "aresample=async=1:first_pts=0",
        "-flvflags", "no_duration_filesize",
        "-f", "flv", output_url
    ]

    consecutive_short_failures = 0
    try:
        while not playlist_stop_event.is_set():
            started = time.monotonic()
            with open(LOG_FILE, "ab") as log_handle:
                process = subprocess.Popen(
                    cmd, stdin=subprocess.DEVNULL, stdout=log_handle,
                    stderr=log_handle, start_new_session=True
                )
                ffmpeg_process = process
                PID_FILE.write_text(str(process.pid))
                rc = await asyncio.to_thread(process.wait)

            PID_FILE.unlink(missing_ok=True)
            ffmpeg_process = None
            if playlist_stop_event.is_set():
                break

            elapsed = time.monotonic() - started
            if elapsed >= 300:
                consecutive_short_failures = 0
            consecutive_short_failures += 1
            log.error(
                "FFmpeg playlist exited (code=%s, runtime=%.1fs); restart %s/10",
                rc, elapsed, consecutive_short_failures
            )
            if consecutive_short_failures >= 10:
                log.error("Stopping playlist after 10 consecutive FFmpeg failures.")
                break

            delay = min(5 * consecutive_short_failures, 30)
            log.info("Retrying YouTube stream in %s seconds.", delay)
            try:
                await asyncio.wait_for(playlist_stop_event.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
    finally:
        if ffmpeg_process and ffmpeg_process.poll() is None:
            ffmpeg_process.terminate()
            try:
                await asyncio.wait_for(asyncio.to_thread(ffmpeg_process.wait), timeout=10)
            except asyncio.TimeoutError:
                ffmpeg_process.kill()
        ffmpeg_process = None
        PID_FILE.unlink(missing_ok=True)


async def settitle(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    context.user_data["awaiting_metadata"] = "title"
    await update.message.reply_text("✏️ अपना YouTube Live Title भेजें (अधिकतम 100 characters)।")


async def setdescription(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    context.user_data["awaiting_metadata"] = "description"
    await update.message.reply_text(
        "📝 अपना Description भेजें। इसमें Hashtags भी जोड़ सकते हैं, जैसे #FreeFire #Gaming #DHARMU।"
    )


async def settags(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    context.user_data["awaiting_metadata"] = "tags"
    await update.message.reply_text(
        "🏷️ Search Tags comma से अलग करके भेजें। उदाहरण: Free Fire, Gaming, DHARMU, Live Stream"
    )


async def metadata_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    meta = get_metadata()
    tags = ", ".join(meta.get("tags", []))
    await update.message.reply_text(
        "📋 CURRENT YOUTUBE METADATA\\n\\n"
        f"Title: {meta.get('title', '')}\\n\\n"
        f"Description: {meta.get('description', '')}\\n\\n"
        f"Tags: {tags}\\n\\n"
        "बदलने के लिए /settitle, /setdescription या /settags भेजें।"
    )


async def youtubehelp(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    await update.message.reply_text(
        "🌍 PUBLIC LIVE API SETUP\n\n"
        "1) Google Cloud Console में project बनाकर YouTube Data API v3 enable करें।\n"
        "2) OAuth Client ID बनाएं (Desktop app) और JSON डाउनलोड करें।\n"
        "3) Render में credentials.json को Secret File के रूप में /etc/secrets/credentials.json पर रखें।\n"
        "4) OAuth token को सुरक्षित रूप से data/youtube_token.json में रखें; Render पर इसे persistent disk में कॉपी करें।\n"
        "5) उसी YouTube channel की OAuth अनुमति जरूरी है; फिर /startpublic भेजें।\n\n"
        "चैनल पर live streaming पहले से enabled होनी चाहिए। Google OAuth और API quota "
        "की अनुमति जरूरी है। credentials.json/token किसी से साझा न करें।"
    )


async def wait_for_ffmpeg_start(task: asyncio.Task, timeout: int = 25) -> bool:
    """Wait until FFmpeg is actually alive, including during a short retry window."""
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if task.done():
            return False
        process = ffmpeg_process
        if process is not None and process.poll() is None:
            return True
        await asyncio.sleep(0.5)
    return False


async def startpublic(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    videos = get_playlist()
    if not videos:
        return await update.message.reply_text("❌ पहले वीडियो भेजें।")
    if is_running():
        return await update.message.reply_text("ℹ️ कोई स्ट्रीम पहले से चल रही है।")
    if not YT_CLIENT_FILE.exists():
        return await update.message.reply_text("❌ credentials.json नहीं मिली। /youtubehelp देखें।")
    try:
        yt = youtube_service()
        meta = get_metadata()
        broadcast = yt.liveBroadcasts().insert(
            part="snippet,status,contentDetails",
            body={
                "snippet": {
                    "title": meta["title"],
                    "description": meta["description"],
                    "tags": meta.get("tags", []),
                    "scheduledStartTime": datetime.now(timezone.utc).isoformat()
                },
                "status": {"privacyStatus": "public"},
                "contentDetails": {
                    "enableAutoStart": True,
                    "enableAutoStop": True,
                    "latencyPreference": "low"
                }
            }
        ).execute()
        stream = yt.liveStreams().insert(
            part="snippet,cdn",
            body={
                "snippet": {"title": "DHARMU LIVE STREAM"},
                "cdn": {
                    "ingestionType": "rtmp",
                    "resolution": "variable",
                    "frameRate": "30fps"
                }
            }
        ).execute()
        yt.liveBroadcasts().bind(
            part="id,contentDetails",
            id=broadcast["id"], streamId=stream["id"]
        ).execute()
        info = stream["cdn"]["ingestionInfo"]
        output_url = info["ingestionAddress"].rstrip("/") + "/" + info["streamName"]
        BROADCAST_FILE.write_text(json.dumps({
            "broadcast_id": broadcast["id"],
            "stream_id": stream["id"]
        }))
        saved_thumb = THUMB.with_suffix(".jpg")
        if saved_thumb.exists():
            try:
                from googleapiclient.http import MediaFileUpload
                yt.thumbnails().set(
                    videoId=broadcast["id"],
                    media_body=MediaFileUpload(str(saved_thumb), mimetype="image/jpeg")
                ).execute()
            except Exception:
                log.exception("Thumbnail upload during broadcast setup failed")
        global playlist_task
        playlist_task = asyncio.create_task(run_playlist(output_url, videos))
        if not await wait_for_ffmpeg_start(playlist_task, timeout=25):
            PID_FILE.unlink(missing_ok=True)
            raise RuntimeError("FFmpeg stream शुरू नहीं कर पाया; data/ffmpeg.log जाँचें।")
        await update.message.reply_text(
            "🔴 YouTube पर Public broadcast बनाया गया है और वीडियो भेजा जा रहा है।\n"
            "लाइव लिंक: https://www.youtube.com/watch?v=" + broadcast["id"] +
            "\nYouTube को stream पहचानने में थोड़ा समय लग सकता है। Studio में पुष्टि करें।"
        )
    except Exception as e:
        log.exception("Public Live start failed")
        await update.message.reply_text("❌ Public Live शुरू नहीं हुआ: " + str(e)[:650])


async def starturl(update: Update, context: ContextTypes.DEFAULT_TYPE):
    """Relay a publicly accessible YouTube live that the user is authorized to rebroadcast."""
    global ffmpeg_process
    if not admin_only(update):
        return await deny(update)
    if context.args:
        source_url = context.args[0].strip()
        if not (source_url.startswith("https://") or source_url.startswith("http://")) or ("youtube.com/" not in source_url and "youtu.be/" not in source_url):
            return await update.message.reply_text("❌ सही YouTube Live URL दें: /starturl")
        URL_FILE.write_text(source_url)
        try: URL_FILE.chmod(0o600)
        except OSError: pass
    elif not URL_FILE.exists():
        context.user_data["awaiting_source_url"] = True
        return await update.message.reply_text("🔗 जिस YouTube LIVE को रीस्ट्रीम करने का अधिकार आपके पास है, उसका URL भेजें।\nPrivate/members-only/DRM या geo-restricted streams काम नहीं करेंगी।")
    else:
        source_url = URL_FILE.read_text().strip()

    if is_running():
        return await update.message.reply_text("ℹ️ पहले से एक स्ट्रीम चल रही है। /stoplive करें।")
    if not YT_CLIENT_FILE.exists():
        return await update.message.reply_text("❌ credentials.json नहीं मिली। पहले /youtubehelp सेटअप करें।")
    if shutil.which("yt-dlp") is None or shutil.which("ffmpeg") is None:
        return await update.message.reply_text("❌ yt-dlp या FFmpeg इंस्टॉल नहीं है। pip install -r requirements.txt और FFmpeg install करें।")

    await update.message.reply_text("⏳ Source जाँची जा रही है और आपके चैनल पर broadcast बनाया जा रहा है...")
    try:
        resolved = subprocess.run(["yt-dlp", "--no-warnings", "--no-playlist", "-f", "best", "-g", source_url], capture_output=True, text=True, timeout=60)
        media_urls = [line.strip() for line in (resolved.stdout or "").splitlines() if line.strip()]
        if resolved.returncode != 0 or not media_urls:
            raise RuntimeError("yt-dlp source नहीं खोल पाया: " + (resolved.stderr or "URL unavailable")[-450:])
        if len(media_urls) != 1:
            raise RuntimeError("इस लाइव में अलग audio/video URLs हैं; combined format उपलब्ध नहीं।")

        yt = youtube_service(); meta = get_metadata()
        broadcast = yt.liveBroadcasts().insert(part="snippet,status,contentDetails", body={
            "snippet": {"title": meta["title"], "description": meta["description"], "tags": meta.get("tags", []), "scheduledStartTime": datetime.now(timezone.utc).isoformat()},
            "status": {"privacyStatus": "public"},
            "contentDetails": {"enableAutoStart": True, "enableAutoStop": True, "latencyPreference": "low"}
        }).execute()
        stream = yt.liveStreams().insert(part="snippet,cdn", body={
            "snippet": {"title": "DHARMU URL RESTREAM"},
            "cdn": {"ingestionType": "rtmp", "resolution": "variable", "frameRate": "30fps"}
        }).execute()
        yt.liveBroadcasts().bind(part="id,contentDetails", id=broadcast["id"], streamId=stream["id"]).execute()
        ingest = stream["cdn"]["ingestionInfo"]
        output_url = ingest["ingestionAddress"].rstrip("/") + "/" + ingest["streamName"]
        BROADCAST_FILE.write_text(json.dumps({"broadcast_id": broadcast["id"], "stream_id": stream["id"], "mode": "url"}))
        cmd = [ffmpeg_executable(), "-hide_banner", "-loglevel", "warning", "-user_agent", "Mozilla/5.0", "-i", media_urls[0],
               "-map", "0:v:0", "-map", "0:a:0?", "-c:v", "libx264", "-preset", "veryfast", "-tune", "zerolatency",
               "-pix_fmt", "yuv420p", "-r", "30", "-g", "60", "-b:v", "2500k", "-maxrate", "2500k", "-bufsize", "5000k",
               "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-f", "flv", output_url]
        log_handle = open(LOG_FILE, "ab")
        ffmpeg_process = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=log_handle, stderr=log_handle, start_new_session=True)
        PID_FILE.write_text(str(ffmpeg_process.pid))
        await asyncio.sleep(8)
        if ffmpeg_process.poll() is not None:
            PID_FILE.unlink(missing_ok=True)
            raise RuntimeError("FFmpeg stream नहीं भेज पाया। data/ffmpeg.log देखें; source unsupported/offline हो सकती है।")
        await update.message.reply_text("🔴 URL रीस्ट्रीमिंग शुरू हो गई है।\nआपके चैनल का लाइव: https://www.youtube.com/watch?v=" + broadcast["id"] + "\nYouTube Studio में Preview/Go Live जाँचें। /stoplive से बंद करें।")
    except Exception as e:
        log.exception("URL restream failed")
        await update.message.reply_text("❌ URL रीस्ट्रीम शुरू नहीं हुई: " + str(e)[:700])


async def startlive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ffmpeg_process
    if not admin_only(update):
        return await deny(update)
    videos = get_playlist()
    if not videos:
        await update.message.reply_text("❌ पहले वीडियो भेजें।")
        return
    key = get_key()
    if not key:
        await update.message.reply_text("❌ पहले /setkey से Stream Key सेट करें।")
        return
    if is_running():
        await update.message.reply_text("ℹ️ लाइव स्ट्रीम पहले से चल रही है।")
        return

    try:
        executable = ffmpeg_executable()
        probe = subprocess.run([executable, "-version"], capture_output=True, text=True, timeout=10)
        if probe.returncode != 0:
            detail = (probe.stderr or probe.stdout or "FFmpeg version check failed")[-1200:]
            return await update.message.reply_text("❌ FFmpeg मौजूद है लेकिन चल नहीं रहा:\n" + detail)
    except Exception as exc:
        return await update.message.reply_text("❌ FFmpeg जाँच विफल: " + str(exc))

    output = f"{RTMP_BASE}/{key}"
    try:
        # Keep this attempt's log separate from any previous failed attempt.
        LOG_FILE.write_text("", encoding="utf-8")
        global playlist_task
        playlist_task = asyncio.create_task(run_playlist(output, videos))
        if not await wait_for_ffmpeg_start(playlist_task, timeout=25):
            PID_FILE.unlink(missing_ok=True)
            task_error = None
            if playlist_task.done() and not playlist_task.cancelled():
                try:
                    task_error = playlist_task.exception()
                except Exception as exc:
                    task_error = exc
            detail = str(task_error) if task_error else ffmpeg_log_tail(2200)
            await update.message.reply_text("❌ FFmpeg शुरू नहीं हुआ। असली Error:\n" + detail[-2600:])
            return
        await update.message.reply_text(
            "🔴 Playlist Live शुरू! वीडियो क्रम से चलेंगे और आखिरी के बाद पहला फिर चलेगा।"
        )
    except Exception as e:
        await update.message.reply_text(f"❌ स्ट्रीम शुरू करने में त्रुटि: {e}")



async def stoplive(update: Update, context: ContextTypes.DEFAULT_TYPE):
    global ffmpeg_process
    if not admin_only(update):
        return await deny(update)
    stopped = False
    global playlist_task, playlist_stop_event
    if playlist_stop_event and not playlist_stop_event.is_set():
        playlist_stop_event.set()
        stopped = True
    if ffmpeg_process and ffmpeg_process.poll() is None:
        ffmpeg_process.terminate()
        try:
            ffmpeg_process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            ffmpeg_process.kill()
        stopped = True
    elif PID_FILE.exists():
        try:
            os.kill(int(PID_FILE.read_text().strip()), signal.SIGTERM)
            stopped = True
        except Exception:
            pass
    if playlist_task and not playlist_task.done():
        try:
            await asyncio.wait_for(playlist_task, timeout=12)
        except asyncio.TimeoutError:
            playlist_task.cancel()
        playlist_task = None
    PID_FILE.unlink(missing_ok=True)
    if BROADCAST_FILE.exists():
        try:
            saved = json.loads(BROADCAST_FILE.read_text())
            youtube_service().liveBroadcasts().transition(
                broadcastStatus="complete", id=saved["broadcast_id"], part="status"
            ).execute()
            BROADCAST_FILE.unlink(missing_ok=True)
        except Exception:
            log.exception("YouTube broadcast completion failed")
    await update.message.reply_text("⏹️ स्ट्रीमिंग प्रोसेस बंद कर दी गई।" if stopped else "ℹ️ कोई स्ट्रीम चालू नहीं मिली।")



async def playlist_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    items = get_playlist()
    if not items:
        return await update.message.reply_text("📭 Playlist खाली है। वीडियो भेजकर जोड़ें।")
    lines = [f"🎞️ PLAYLIST: {len(items)}/40"]
    lines.extend(f"{i}. {Path(item).name}" for i, item in enumerate(items, 1))
    await update.message.reply_text("\n".join(lines))


async def clearplaylist(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    if is_running():
        return await update.message.reply_text("पहले /stoplive करें।")
    for item in get_playlist():
        Path(item).unlink(missing_ok=True)
    save_playlist([])
    await update.message.reply_text("🗑️ Playlist खाली कर दी गई।")


async def status(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not admin_only(update):
        return await deny(update)
    video = get_playlist()
    await update.message.reply_text(
        "📊 BOT STATUS\n"
        f"वीडियो: {'सेट है' if video else 'नहीं है'}\n"
        f"Stream Key: {'सेट है' if get_key() else 'नहीं है'}\n"
        f"FFmpeg process: {'चल रहा है' if is_running() else 'बंद है'}\n\n"
        "ध्यान दें: FFmpeg चलना YouTube पर सार्वजनिक LIVE होने की गारंटी नहीं है; "
        "YouTube Studio में Preview और Go Live भी जाँचें।"
    )


def shutdown_ffmpeg():
    """Stop the FFmpeg child when Render sends SIGTERM or the bot exits."""
    global ffmpeg_process
    if ffmpeg_process and ffmpeg_process.poll() is None:
        ffmpeg_process.terminate()
        try:
            ffmpeg_process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            ffmpeg_process.kill()
            ffmpeg_process.wait(timeout=5)
    ffmpeg_process = None
    PID_FILE.unlink(missing_ok=True)


def main():
    if not TOKEN or not ADMIN_ID:
        raise SystemExit("BOT_TOKEN और ADMIN_ID environment variables में सेट करें।")
    builder = Application.builder().token(TOKEN)
    if LOCAL_BOT_API:
        builder = (builder.base_url(TELEGRAM_API_BASE_URL)
                          .base_file_url(TELEGRAM_FILE_BASE_URL)
                          .local_mode(True))
        log.info("Using Telegram Local Bot API Server: %s", TELEGRAM_API_BASE_URL)
    else:
        log.info("Using Telegram hosted Bot API (20 MB download limit)")
    app = builder.build()
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("help", help_cmd))
    app.add_handler(CommandHandler("setkey", setkey))
    app.add_handler(CommandHandler("startlive", startlive))
    app.add_handler(CommandHandler("startpublic", startpublic))
    app.add_handler(CommandHandler("starturl", starturl))
    app.add_handler(CommandHandler("youtubehelp", youtubehelp))
    app.add_handler(CommandHandler("settitle", settitle))
    app.add_handler(CommandHandler("setdescription", setdescription))
    app.add_handler(CommandHandler("settags", settags))
    app.add_handler(CommandHandler("metadata", metadata_cmd))
    app.add_handler(CommandHandler("stoplive", stoplive))
    app.add_handler(CommandHandler("playlist", playlist_cmd))
    app.add_handler(CommandHandler("clearplaylist", clearplaylist))
    app.add_handler(CommandHandler("status", status))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_text))
    app.add_handler(MessageHandler(filters.VIDEO | filters.Document.ALL, receive_media))
    app.add_handler(MessageHandler(filters.PHOTO, receive_photo))
    log.info("Bot polling started")
    try:
        app.run_polling(drop_pending_updates=True)
    finally:
        shutdown_ffmpeg()


if __name__ == "__main__":
    main()
