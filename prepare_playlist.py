"""Normalize the seed playlist once after it has been copied to persistent storage."""
import json
import os
import subprocess
from pathlib import Path

from video_utils import normalize_video

DATA = Path(os.getenv("DATA_DIR", "data"))
PLAYLIST = DATA / "playlist.json"
MARKER = DATA / ".normalized_720p_v1"


def resolve_item(item: str) -> Path:
    path = Path(item)
    if path.is_absolute():
        return path
    # Legacy playlists use paths such as data/video_01.mp4. Prefer the mounted disk.
    return DATA / path.name


def is_normalized(path: Path) -> bool:
    probe = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries",
            "stream=codec_type,codec_name,width,height,r_frame_rate,sample_rate,channels",
            "-of", "json", str(path),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if probe.returncode != 0:
        return False
    try:
        streams = json.loads(probe.stdout).get("streams", [])
        video = next(s for s in streams if s.get("codec_type") == "video")
        audio = next(s for s in streams if s.get("codec_type") == "audio")
        return (
            video.get("codec_name") == "h264"
            and video.get("width") == 1280
            and video.get("height") == 720
            and video.get("r_frame_rate") == "30/1"
            and audio.get("codec_name") == "aac"
            and audio.get("sample_rate") == "44100"
            and audio.get("channels") == 2
        )
    except (StopIteration, ValueError, TypeError):
        return False


def main() -> None:
    DATA.mkdir(parents=True, exist_ok=True)
    if MARKER.exists() or not PLAYLIST.exists():
        return
    try:
        items = json.loads(PLAYLIST.read_text(encoding="utf-8"))
    except Exception as exc:
        raise SystemExit(f"Could not read playlist.json: {exc}")

    normalized = []
    for index, item in enumerate(items, start=1):
        source = resolve_item(str(item))
        if not source.is_file():
            print(f"[seed] Missing playlist item, skipping: {source}", flush=True)
            continue
        if is_normalized(source):
            print(f"[seed] Already normalized {index}/{len(items)}: {source.name}", flush=True)
            normalized.append(str(source.resolve()))
            continue
        temp = source.with_name(source.stem + ".normalizing.mp4")
        print(f"[seed] Normalizing video {index}/{len(items)}: {source.name}", flush=True)
        normalize_video(source, temp)
        temp.replace(source)
        normalized.append(str(source.resolve()))

    PLAYLIST.write_text(json.dumps(normalized, ensure_ascii=False, indent=2), encoding="utf-8")
    MARKER.write_text("720p/30fps H.264 + AAC 44.1kHz\n", encoding="utf-8")
    print(f"[seed] Playlist ready: {len(normalized)} normalized videos", flush=True)


if __name__ == "__main__":
    main()
