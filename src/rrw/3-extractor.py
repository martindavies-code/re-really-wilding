"""Segment download, Gemini analysis and (re-)rendering."""
from __future__ import annotations

import base64
import contextlib
import logging
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path

from pydantic import BaseModel, Field

from .config import Settings, build_thinking_config, load_shows, normalize_tags
from .gif_maker import probe_duration, render_gif
from .retry import retry_with_backoff
from .store import ClipRecord, StateStore

log = logging.getLogger(__name__)

INLINE_LIMIT_BYTES = 15 * 1024 * 1024


class ClipAnalysis(BaseModel):
    local_start_sec: float
    local_end_sec: float
    loop_quality_score: int
    description: str
    reaction_tags: list[str] = Field(default_factory=list)
    show_tags: list[str] = Field(default_factory=list)
    suggested_caption: str = ""


@contextlib.contextmanager
def optional_cookies_file(cookies_b64: str) -> Iterator[Path | None]:
    if not cookies_b64 or not cookies_b64.strip():
        yield None
        return
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "cookies.txt"
        path.write_bytes(base64.b64decode(cookies_b64.strip()))
        yield path


def download_segment(
    url: str,
    source_start_sec: float,
    source_end_sec: float,
    output_mp4: Path,
    cookies_b64: str = "",
) -> Path:
    pad_start = max(0.0, source_start_sec - 3.0)
    pad_end = source_end_sec + 3.0
    output_mp4 = Path(output_mp4)
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    with optional_cookies_file(cookies_b64) as cookie_path:
        cmd = [
            sys.executable, "-m", "yt_dlp", "--no-playlist", "--quiet", "--no-warnings",
            "--download-sections", f"*{pad_start:.2f}-{pad_end:.2f}",
            "--force-keyframes-at-cuts",
            "-f", "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[ext=mp4]/best",
            "--merge-output-format", "mp4",
            "-o", str(output_mp4), url,
        ]
        if cookie_path is not None:
            cmd += ["--cookies", str(cookie_path)]

        def _run() -> None:
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
            if proc.returncode != 0:
                raise RuntimeError(f"yt-dlp failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()[-800:]}")

        retry_with_backoff(_run, max_attempts=3, base_delay=2.0, retryable_exceptions=(RuntimeError,))
    if not output_mp4.exists():
        raise RuntimeError(f"yt-dlp reported success but {output_mp4} was not created")
    return output_mp4


def clamp_clip_bounds(
    start_sec: float,
    end_sec: float,
    raw_duration_sec: float,
    min_dur: float = 1.5,
    max_dur: float = 5.0,
) -> tuple[float, float]:
    raw = max(0.0, float(raw_duration_sec))
    if raw <= 0.0:
        return 0.0, 0.0
    if end_sec < start_sec:
        start_sec, end_sec = end_sec, start_sec
    min_d = min(min_dur, raw)
    max_d = min(max_dur, raw)
    start = min(max(0.0, start_sec), raw)
    end = min(max(end_sec, start), raw)
    dur = end - start
    if dur > max_d:
        end = start + max_d
    elif dur < min_d:
        end = start + min_d
        if end > raw:
            end = raw
            start = max(0.0, raw - min_d)
    return round(start, 3), round(end, 3)


def _analysis_prompt(show_name: str, raw_duration_sec: float, default_tags: list[str]) -> str:
    return (
        f"You are selecting a looping reaction GIF from a clip of the UK TV programme '{show_name}'.\n"
        f"The video is {raw_duration_sec:.2f} seconds long. Choose the single best moment of 1.5 to 5.0 seconds "
        f"inside [0.0, {raw_duration_sec:.2f}] seconds that loops cleanly and works as a reaction in a messaging app. "
        "Avoid scene-cut flashes at the start or end. Return local_start_sec and local_end_sec in seconds relative to "
        "the start of this video file.\n"
        "Give loop_quality_score as an integer from 1 (poor loop) to 10 (perfect loop), and a one-sentence description.\n"
        "Provide 5 to 8 reaction_tags: everyday messaging-app reactions such as shocked, what, awkward, confused, "
        "nope, panic, side eye, oh dear, judging you. Provide 3 to 5 show_tags (programme, presenters, channel, era) "
        f"separately; these may include: {', '.join(default_tags) or 'none'}.\n"
        "suggested_caption is a short caption (max 8 words) or an empty string if none suits."
    )


def analyse_segment_with_gemini(
    segment_mp4: Path,
    show_name: str,
    raw_duration_sec: float,
    default_tags: list[str],
    settings: Settings,
) -> ClipAnalysis:
    if not settings.gemini_api_key:
        raise RuntimeError("GEMINI_API_KEY is not set; cannot analyse clips")
    from google import genai
    from google.genai import types

    client = genai.Client(api_key=settings.gemini_api_key)
    segment_mp4 = Path(segment_mp4)
    prompt = _analysis_prompt(show_name, raw_duration_sec, default_tags)
    # No temperature/top_p/top_k: Gemini 4 models ignore or reject them.
    config = types.GenerateContentConfig(
        response_mime_type="application/json",
        response_schema=ClipAnalysis,
        thinking_config=build_thinking_config(settings.gemini_thinking_level),
        max_output_tokens=16384,
    )
    uploaded = None
    try:
        if segment_mp4.stat().st_size < INLINE_LIMIT_BYTES:
            video_part = types.Part.from_bytes(data=segment_mp4.read_bytes(), mime_type="video/mp4")
        else:
            uploaded = client.files.upload(file=str(segment_mp4), config=types.UploadFileConfig(mime_type="video/mp4"))
            deadline = time.monotonic() + 300
            while getattr(uploaded.state, "name", str(uploaded.state)) == "PROCESSING":
                if time.monotonic() > deadline:
                    raise RuntimeError("Timed out waiting for Gemini file processing")
                time.sleep(2)
                uploaded = client.files.get(name=uploaded.name)
            if getattr(uploaded.state, "name", str(uploaded.state)) == "FAILED":
                raise RuntimeError("Gemini file processing failed")
            video_part = types.Part.from_uri(file_uri=uploaded.uri, mime_type="video/mp4")

        response = retry_with_backoff(
            lambda: client.models.generate_content(
                model=settings.gemini_model, contents=[video_part, prompt], config=config
            ),
            max_attempts=3,
            base_delay=2.0,
        )
    finally:
        if uploaded is not None:
            try:
                client.files.delete(name=uploaded.name)
            except Exception as exc:  # pragma: no cover - cleanup best effort
                log.warning("Could not delete uploaded Gemini file: %s", exc)

    parsed = getattr(response, "parsed", None)
    analysis = parsed if isinstance(parsed, ClipAnalysis) else ClipAnalysis.model_validate_json(response.text)
    start, end = clamp_clip_bounds(analysis.local_start_sec, analysis.local_end_sec, raw_duration_sec)
    return analysis.model_copy(
        update={
            "local_start_sec": start,
            "local_end_sec": end,
            "loop_quality_score": max(0, min(10, analysis.loop_quality_score)),
            "reaction_tags": normalize_tags(analysis.reaction_tags),
            "show_tags": normalize_tags(analysis.show_tags),
            "suggested_caption": analysis.suggested_caption.strip(),
        }
    )


def _failure_message(exc: Exception, settings: Settings | None = None) -> str:
    msg = str(exc)
    if settings is not None:
        msg = settings.redact(msg)
    low = msg.lower()
    if "sign in" in low or "bot" in low or "confirm you" in low:
        msg += (
            " | Hint: YouTube blocked this download as a bot check. Set YOUTUBE_COOKIES_B64 "
            "(base64 Netscape cookies.txt) or upload the clip manually."
        )
    return msg[:1500]


def render_batch(store: StateStore, settings: Settings, limit: int = 10) -> dict:
    shows_tags: dict[str, list[str]] = {}
    try:
        shows_tags = {s.name: s.default_tags for s in load_shows(settings.shows_config_path)}
    except Exception as exc:
        log.warning("Could not load shows config: %s", exc)

    clips = store.list_clips(statuses={"candidate", "uploaded_pending_ai"}, limit=limit)
    rendered: list[int] = []
    failed: list[int] = []
    for n, clip in enumerate(clips):
        if n > 0 and settings.request_delay_sec > 0:
            time.sleep(settings.request_delay_sec)
        try:
            if clip.status == "candidate":
                video = store.get_video(clip.video_id)
                if video is None:
                    raise RuntimeError(f"Video {clip.video_id} missing from state")
                raw_rel = f"raw/clip_{clip.id}.mp4"
                download_segment(
                    video.url, clip.source_start_sec, clip.source_end_sec,
                    settings.workspace_dir / raw_rel, settings.youtube_cookies_b64,
                )
            else:
                raw_rel = clip.raw_clip_relpath
                if not raw_rel or not (settings.workspace_dir / raw_rel).exists():
                    raise FileNotFoundError(f"Uploaded file missing: {raw_rel or '(no path)'}")
            raw_path = settings.workspace_dir / raw_rel
            raw_duration = probe_duration(raw_path)
            defaults = clip.show_tags or shows_tags.get(clip.show_name, [])
            analysis = analyse_segment_with_gemini(raw_path, clip.show_name, raw_duration, defaults, settings)
            start, end = clamp_clip_bounds(analysis.local_start_sec, analysis.local_end_sec, raw_duration)
            gif_rel = f"media/clip_{clip.id}.gif"
            _, size = render_gif(
                raw_path, settings.workspace_dir / gif_rel, start, end,
                analysis.suggested_caption, settings.max_gif_bytes,
            )
            show_tags = normalize_tags(list(analysis.show_tags) + [t for t in defaults])
            store.update_clip_rendered(
                clip.id,
                raw_clip_relpath=raw_rel,
                raw_duration_sec=raw_duration,
                local_start_sec=start,
                local_end_sec=end,
                gif_relpath=gif_rel,
                file_size_bytes=size,
                loop_quality_score=analysis.loop_quality_score,
                description=analysis.description,
                reaction_tags=analysis.reaction_tags,
                show_tags=show_tags,
                caption_text=analysis.suggested_caption,
            )
            rendered.append(clip.id)
        except Exception as exc:
            log.error("Clip %s failed: %s", clip.id, exc)
            store.update_clip_status(clip.id, status="failed", error_message=_failure_message(exc, settings))
            failed.append(clip.id)
    return {"processed": len(clips), "rendered": rendered, "failed": failed}


def rerender_single_clip(
    store: StateStore,
    settings: Settings,
    clip_id: int,
    local_start_sec: float,
    local_end_sec: float,
    caption_text: str,
    reviewed_by: str = "",
) -> ClipRecord:
    clip = store.get_clip(clip_id)
    if clip is None:
        raise KeyError(f"Clip {clip_id} not found")
    raw_path = settings.workspace_dir / clip.raw_clip_relpath if clip.raw_clip_relpath else None
    if raw_path is None or not raw_path.exists():
        raise FileNotFoundError(f"Raw clip for {clip_id} is missing ({clip.raw_clip_relpath or 'no path'})")
    raw = clip.raw_duration_sec or probe_duration(raw_path)
    start = max(0.0, min(local_start_sec, raw))
    end = max(start, min(local_end_sec, raw))
    if end - start < 0.5:
        raise ValueError(f"Trim window must be at least 0.5s inside [0, {raw:.2f}] (got {end - start:.2f}s)")
    gif_rel = f"media/clip_{clip_id}.gif"
    _, size = render_gif(raw_path, settings.workspace_dir / gif_rel, start, end, caption_text, settings.max_gif_bytes)
    return store.update_clip_rerendered(
        clip_id,
        local_start_sec=start,
        local_end_sec=end,
        gif_relpath=gif_rel,
        file_size_bytes=size,
        caption_text=caption_text,
        reviewed_by=reviewed_by,
    )
