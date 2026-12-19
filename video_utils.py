"""Video normalization helpers for stable FFmpeg concat playlists."""
from __future__ import annotations

import shutil
import subprocess
from pathlib import Path


def _binary(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise RuntimeError(f"{name} executable was not found in PATH")
    return path


def normalize_video(source: str | Path, destination: str | Path) -> None:
    """Convert one input to the bot's common 1280x720/30fps/H.264/AAC format."""
    source = Path(source)
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)

    probe = subprocess.run(
        [
            _binary("ffprobe"), "-v", "error", "-select_streams", "a:0",
            "-show_entries", "stream=index", "-of", "csv=p=0", str(source),
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    if probe.returncode != 0:
        raise RuntimeError("ffprobe could not read the uploaded video: " + (probe.stderr or "")[-800:])

    has_audio = bool(probe.stdout.strip())
    cmd = [_binary("ffmpeg"), "-hide_banner", "-loglevel", "error", "-y", "-i", str(source)]
    if not has_audio:
        cmd += ["-f", "lavfi", "-i", "anullsrc=channel_layout=stereo:sample_rate=44100"]

    cmd += ["-map", "0:v:0"]
    cmd += ["-map", "0:a:0" if has_audio else "1:a:0"]
    cmd += [
        "-vf",
        "scale=1280:720:force_original_aspect_ratio=decrease:force_divisible_by=2,"
        "pad=1280:720:(ow-iw)/2:(oh-ih)/2,setsar=1,fps=30,format=yuv420p",
        "-af", "aresample=44100,aformat=sample_fmts=fltp:channel_layouts=stereo",
        "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
        "-b:v", "2500k", "-maxrate", "2500k", "-bufsize", "5000k",
        "-g", "60", "-keyint_min", "60", "-sc_threshold", "0",
        "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
        "-r", "30", "-movflags", "+faststart",
    ]
    if not has_audio:
        cmd += ["-shortest"]
    cmd.append(str(destination))

    result = subprocess.run(cmd, capture_output=True, text=True, timeout=None)
    if result.returncode != 0 or not destination.exists() or destination.stat().st_size == 0:
        destination.unlink(missing_ok=True)
        raise RuntimeError("FFmpeg video normalization failed: " + (result.stderr or "unknown error")[-1600:])
