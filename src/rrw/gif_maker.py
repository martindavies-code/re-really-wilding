"""Cross-platform FFmpeg two-pass GIF renderer."""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

QUALITY_LADDER: list[tuple[int, int, int]] = [(15, 480, 24), (12, 360, 18), (10, 320, 16)]

_FONT_CANDIDATES = [
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"),
    Path("/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"),
    Path("/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"),
    Path("/System/Library/Fonts/Supplemental/Arial Bold.ttf"),
    Path("/Library/Fonts/Arial Bold.ttf"),
    Path("C:/Windows/Fonts/arialbd.ttf"),
    Path("C:/Windows/Fonts/arial.ttf"),
    Path("C:/Windows/Fonts/segoeui.ttf"),
]


def check_ffmpeg_available() -> None:
    missing = [t for t in ("ffmpeg", "ffprobe") if shutil.which(t) is None]
    if missing:
        raise RuntimeError(f"Required tool(s) not found on PATH: {', '.join(missing)}")


def probe_duration(video_path: Path) -> float:
    proc = subprocess.run(
        [
            "ffprobe", "-v", "error", "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1", str(video_path),
        ],
        capture_output=True, text=True, check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed: {proc.stderr.strip()[-500:]}")
    try:
        return float(proc.stdout.strip().splitlines()[0])
    except (ValueError, IndexError) as exc:
        raise RuntimeError(f"Could not parse ffprobe duration: {proc.stdout!r}") from exc


def find_system_font() -> Path | None:
    for p in _FONT_CANDIDATES:
        if p.exists():
            return p
    return None


def escape_ffmpeg_filter_path(path: Path) -> str:
    s = str(Path(path).resolve()).replace("\\", "/")
    return s.replace(":", "\\:").replace("'", "\\'")


def _run_ffmpeg(cmd: list[str]) -> None:
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg failed (exit {proc.returncode}): {proc.stderr.strip()[-800:]}")


def render_gif(
    input_mp4: Path,
    output_gif: Path,
    start_sec: float,
    end_sec: float,
    caption_text: str = "",
    max_bytes: int = 8_388_608,
) -> tuple[Path, int]:
    check_ffmpeg_available()
    input_mp4, output_gif = Path(input_mp4), Path(output_gif)
    duration = end_sec - start_sec
    if duration <= 0:
        raise ValueError(f"end_sec must be greater than start_sec ({start_sec}..{end_sec})")
    output_gif.parent.mkdir(parents=True, exist_ok=True)
    output_gif_tmp = output_gif.with_name(output_gif.stem + ".tmp.gif")
    caption = caption_text.strip()
    font = find_system_font()
    size_bytes = 0

    with tempfile.TemporaryDirectory() as td:
        tdir = Path(td)
        palette_png = tdir / "palette.png"
        caption_path = tdir / "caption.txt"
        if caption:
            caption_path.write_text(textwrap.fill(caption, width=26), encoding="utf-8")
        escaped_caption = escape_ffmpeg_filter_path(caption_path)
        fontfile_part = f"fontfile='{escape_ffmpeg_filter_path(font)}':" if font else ""

        for fps, width, fontsize in QUALITY_LADDER:
            base_vf = f"yadif=mode=0:parity=-1:deint=1,fps={fps},scale={width}:-2:flags=lanczos,setsar=1"
            if caption:
                base_vf += (
                    f",drawtext=textfile='{escaped_caption}':expansion=none:{fontfile_part}fontsize={fontsize}"
                    ":fontcolor=white:borderw=2:bordercolor=black:x=(w-text_w)/2:y=h-th-14:line_spacing=4"
                )
            _run_ffmpeg([
                "ffmpeg", "-y", "-ss", f"{start_sec:.3f}", "-t", f"{duration:.3f}",
                "-i", str(input_mp4), "-vf", f"{base_vf},palettegen=stats_mode=diff", str(palette_png),
            ])
            _run_ffmpeg([
                "ffmpeg", "-y", "-ss", f"{start_sec:.3f}", "-t", f"{duration:.3f}",
                "-i", str(input_mp4), "-i", str(palette_png),
                "-lavfi", f"[0:v]{base_vf}[x];[x][1:v]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle",
                "-loop", "0", str(output_gif_tmp),
            ])
            os.replace(output_gif_tmp, output_gif)
            size_bytes = output_gif.stat().st_size
            if size_bytes <= max_bytes:
                break
    return output_gif, size_bytes
