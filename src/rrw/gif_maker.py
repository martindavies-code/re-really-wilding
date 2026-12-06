"""Cross-platform FFmpeg two-pass GIF renderer."""

from __future__ import annotations

import os
import tempfile
import textwrap
from pathlib import Path

from .errors import MediaToolError, ValidationError
from .process import resolve_executable, run_command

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
    resolve_executable("ffmpeg")
    resolve_executable("ffprobe")


def probe_duration(video_path: Path) -> float:
    ffprobe = resolve_executable("ffprobe")
    proc = run_command(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "format=duration",
            "-of",
            "default=noprint_wrappers=1:nokey=1",
            str(video_path),
        ],
        timeout_sec=30.0,
        label="ffprobe",
    )
    if proc.returncode != 0:
        raise MediaToolError(f"ffprobe failed: {proc.stderr.strip()[-500:]}")
    try:
        return float(proc.stdout.strip().splitlines()[0])
    except (ValueError, IndexError) as exc:
        raise MediaToolError(f"Could not parse ffprobe duration: {proc.stdout!r}") from exc


def find_system_font() -> Path | None:
    for p in _FONT_CANDIDATES:
        if p.exists():
            return p
    return None


def escape_ffmpeg_filter_path(path: Path) -> str:
    s = str(Path(path).resolve()).replace("\\", "/")
    return s.replace(":", "\\:").replace("'", "\\'")


def _run_ffmpeg(cmd: list[str]) -> None:
    proc = run_command(cmd, timeout_sec=180.0, label="ffmpeg")
    if proc.returncode != 0:
        raise MediaToolError(
            f"ffmpeg failed (exit {proc.returncode}): {proc.stderr.strip()[-800:]}"
        )


def render_gif(
    input_mp4: Path,
    output_gif: Path,
    start_sec: float,
    end_sec: float,
    caption_text: str = "",
    max_bytes: int = 8_388_608,
) -> tuple[Path, int]:
    ffmpeg = resolve_executable("ffmpeg")
    resolve_executable("ffprobe")
    input_mp4, output_gif = Path(input_mp4), Path(output_gif)
    duration = end_sec - start_sec
    if start_sec < 0 or duration <= 0:
        raise ValidationError(
            f"end_sec must be greater than start_sec >= 0 ({start_sec}..{end_sec})"
        )
    output_gif.parent.mkdir(parents=True, exist_ok=True)
    output_gif_tmp = output_gif.with_name(output_gif.stem + ".tmp.gif")
    caption = caption_text.strip()
    font = find_system_font()
    size_bytes = 0

    try:
        with tempfile.TemporaryDirectory() as td:
            tdir = Path(td)
            palette_png = tdir / "palette.png"
            caption_path = tdir / "caption.txt"
            if caption:
                caption_path.write_text(textwrap.fill(caption, width=26), encoding="utf-8")
            escaped_caption = escape_ffmpeg_filter_path(caption_path)
            fontfile_part = f"fontfile='{escape_ffmpeg_filter_path(font)}':" if font else ""

            for fps, width, fontsize in QUALITY_LADDER:
                base_vf = (
                    f"yadif=mode=0:parity=-1:deint=1,fps={fps},"
                    f"scale={width}:-2:flags=lanczos,setsar=1"
                )
                if caption:
                    base_vf += (
                        f",drawtext=textfile='{escaped_caption}':expansion=none:{fontfile_part}"
                        f"fontsize={fontsize}:fontcolor=white:borderw=2:bordercolor=black:"
                        "x=(w-text_w)/2:y=h-th-14:line_spacing=4"
                    )
                _run_ffmpeg(
                    [
                        ffmpeg,
                        "-y",
                        "-ss",
                        f"{start_sec:.3f}",
                        "-t",
                        f"{duration:.3f}",
                        "-i",
                        str(input_mp4),
                        "-vf",
                        f"{base_vf},palettegen=stats_mode=diff",
                        str(palette_png),
                    ]
                )
                _run_ffmpeg(
                    [
                        ffmpeg,
                        "-y",
                        "-ss",
                        f"{start_sec:.3f}",
                        "-t",
                        f"{duration:.3f}",
                        "-i",
                        str(input_mp4),
                        "-i",
                        str(palette_png),
                        "-lavfi",
                        f"[0:v]{base_vf}[x];[x][1:v]paletteuse=dither=bayer:bayer_scale=5:diff_mode=rectangle",
                        "-loop",
                        "0",
                        str(output_gif_tmp),
                    ]
                )
                os.replace(output_gif_tmp, output_gif)
                size_bytes = output_gif.stat().st_size
                if size_bytes <= max_bytes:
                    break
    finally:
        output_gif_tmp.unlink(missing_ok=True)
    return output_gif, size_bytes
