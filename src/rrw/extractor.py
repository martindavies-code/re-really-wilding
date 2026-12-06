"""Segment download, Gemini analysis and (re-)rendering."""

from __future__ import annotations

import base64
import binascii
import contextlib
import logging
import os
import sys
import tempfile
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from google.genai.errors import APIError
from pydantic import BaseModel, Field

from .config import Settings, build_thinking_config, load_shows, normalize_tags, resolve_within
from .errors import (
    ClipNotFoundError,
    ConfigError,
    GeminiError,
    MediaMissingError,
    RRWError,
    ValidationError,
    YouTubeError,
)
from .gif_maker import probe_duration, render_gif
from .process import run_command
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
    try:
        decoded = base64.b64decode(cookies_b64.strip(), validate=True)
    except (binascii.Error, ValueError) as exc:
        raise ConfigError("YOUTUBE_COOKIES_B64 is not valid base64") from exc
    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "cookies.txt"
        path.write_bytes(decoded)
        if os.name != "nt":  # pragma: no cover - POSIX permissions
            os.chmod(path, 0o600)
        yield path


def download_segment(
    url: str,
    source_start_sec: float,
    source_end_sec: float,
    output_mp4: Path,
    cookies_b64: str = "",
) -> Path:
    if not url.strip().startswith(("https://", "http://")):
        raise ValidationError(f"Unsupported video URL scheme: {url!r}")
    pad_start = max(0.0, source_start_sec - 3.0)
    pad_end = max(pad_start + 0.5, source_end_sec + 3.0)
    output_mp4 = Path(output_mp4)
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    with optional_cookies_file(cookies_b64) as cookie_path:
        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--no-playlist",
            "--quiet",
            "--no-warnings",
            "--download-sections",
            f"*{pad_start:.2f}-{pad_end:.2f}",
            "--force-keyframes-at-cuts",
            "-f",
            "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/best[height<=720][ext=mp4]/best[ext=mp4]/best",
            "--merge-output-format",
            "mp4",
            "-o",
            str(output_mp4),
        ]
        if cookie_path is not None:
            cmd += ["--cookies", str(cookie_path)]
        cmd += ["--", url]

        def _run() -> None:
            proc = run_command(cmd, timeout_sec=300.0, label="yt-dlp")
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout).strip()[-800:]
                raise YouTubeError(f"yt-dlp failed (exit {proc.returncode}): {detail}")

        retry_with_backoff(
            _run, max_attempts=3, base_delay=2.0, retryable_exceptions=(YouTubeError,)
        )
    if not output_mp4.exists():
        raise YouTubeError(f"yt-dlp reported success but {output_mp4} was not created")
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
    tags_hint = ", ".join(default_tags) or "none"
    return (
        f"You are selecting a looping reaction GIF from a clip of the UK TV programme "
        f"'{show_name}'.\n"
        f"The video is {raw_duration_sec:.2f} seconds long. Choose the single best moment of "
        f"1.5 to 5.0 seconds inside [0.0, {raw_duration_sec:.2f}] seconds that loops cleanly "
        "and works as a reaction in a messaging app. Avoid scene-cut flashes at the start or end. "
        "Return local_start_sec and local_end_sec in seconds relative to "
        "the start of this video file.\n"
        "Give loop_quality_score as an integer from 1 (poor loop) to 10 (perfect loop), "
        "and a one-sentence description.\n"
        "Provide 5 to 8 reaction_tags: everyday messaging-app reactions such as shocked, what, "
        "awkward, confused, nope, panic, side eye, oh dear, judging you. Provide 3 to 5 show_tags "
        "(programme, presenters, channel, era) separately; "
        f"these may include: {tags_hint}.\n"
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
        raise ConfigError("GEMINI_API_KEY is not set; cannot analyse clips")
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
    uploaded: Any = None
    try:
        if segment_mp4.stat().st_size < INLINE_LIMIT_BYTES:
            video_part = types.Part.from_bytes(data=segment_mp4.read_bytes(), mime_type="video/mp4")
        else:
            uploaded = client.files.upload(
                file=str(segment_mp4),
                config=types.UploadFileConfig(mime_type="video/mp4"),
            )
            uploaded_name = uploaded.name
            if not uploaded_name:
                raise GeminiError("Gemini file upload returned no file name")
            deadline = time.monotonic() + 300
            while getattr(uploaded.state, "name", str(uploaded.state)) == "PROCESSING":
                if time.monotonic() > deadline:
                    raise GeminiError("Timed out waiting for Gemini file processing")
                time.sleep(2)
                uploaded = client.files.get(name=uploaded_name)
            if getattr(uploaded.state, "name", str(uploaded.state)) == "FAILED":
                raise GeminiError("Gemini file processing failed")
            uploaded_uri = uploaded.uri
            if not uploaded_uri:
                raise GeminiError("Gemini uploaded file returned no URI")
            video_part = types.Part.from_uri(file_uri=uploaded_uri, mime_type="video/mp4")

        response = retry_with_backoff(
            lambda: client.models.generate_content(
                model=settings.gemini_model,
                contents=[video_part, prompt],
                config=config,
            ),
            max_attempts=3,
            base_delay=2.0,
            retryable_exceptions=(APIError, OSError, TimeoutError),
            redact=settings.redact,
        )
    finally:
        if uploaded is not None and getattr(uploaded, "name", None):
            try:
                client.files.delete(name=str(uploaded.name))
            except (APIError, OSError, RuntimeError, ValueError) as exc:
                log.warning("Could not delete uploaded Gemini file: %s", settings.redact(str(exc)))

    parsed = getattr(response, "parsed", None)
    if isinstance(parsed, ClipAnalysis):
        analysis = parsed
    else:
        raw_text = response.text
        if not raw_text:
            raise GeminiError("Gemini returned empty analysis response")
        analysis = ClipAnalysis.model_validate_json(raw_text)
    start, end = clamp_clip_bounds(
        analysis.local_start_sec, analysis.local_end_sec, raw_duration_sec
    )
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


def render_batch(store: StateStore, settings: Settings, limit: int = 10) -> dict[str, Any]:
    shows_tags: dict[str, list[str]] = {}
    try:
        shows_tags = {s.name: s.default_tags for s in load_shows(settings.shows_config_path)}
    except ConfigError as exc:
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
                    raise MediaMissingError(f"Video {clip.video_id} missing from state")
                raw_rel = f"raw/clip_{clip.id}.mp4"
                raw_path = resolve_within(settings.workspace_dir, raw_rel)
                download_segment(
                    video.url,
                    clip.source_start_sec,
                    clip.source_end_sec,
                    raw_path,
                    settings.youtube_cookies_b64,
                )
            else:
                raw_rel = clip.raw_clip_relpath
                if not raw_rel:
                    raise MediaMissingError("Uploaded file missing: (no path)")
                raw_path = resolve_within(settings.workspace_dir, raw_rel)
                if not raw_path.exists():
                    raise MediaMissingError(f"Uploaded file missing: {raw_rel}")
            raw_duration = probe_duration(raw_path)
            defaults = clip.show_tags or shows_tags.get(clip.show_name, [])
            analysis = analyse_segment_with_gemini(
                raw_path, clip.show_name, raw_duration, defaults, settings
            )
            start, end = clamp_clip_bounds(
                analysis.local_start_sec, analysis.local_end_sec, raw_duration
            )
            gif_rel = f"media/clip_{clip.id}.gif"
            gif_path = resolve_within(settings.workspace_dir, gif_rel)
            _, size = render_gif(
                raw_path,
                gif_path,
                start,
                end,
                analysis.suggested_caption,
                settings.max_gif_bytes,
            )
            show_tags = normalize_tags(list(analysis.show_tags) + list(defaults))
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
        except (RRWError, APIError, OSError, ValueError, RuntimeError) as exc:
            safe_msg = _failure_message(exc, settings)
            log.error("Clip %s failed: %s", clip.id, safe_msg)
            store.update_clip_status(clip.id, status="failed", error_message=safe_msg)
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
        raise ClipNotFoundError(f"Clip {clip_id} not found")
    if not clip.raw_clip_relpath:
        raise MediaMissingError(f"Raw clip for {clip_id} is missing (no path)")
    raw_path = resolve_within(settings.workspace_dir, clip.raw_clip_relpath)
    if not raw_path.exists():
        raise MediaMissingError(f"Raw clip for {clip_id} is missing ({clip.raw_clip_relpath})")
    raw = clip.raw_duration_sec or probe_duration(raw_path)
    start = max(0.0, min(local_start_sec, raw))
    end = max(start, min(local_end_sec, raw))
    if end - start < 0.5:
        raise ValidationError(
            f"Trim window must be at least 0.5s inside [0, {raw:.2f}] (got {end - start:.2f}s)"
        )
    gif_rel = f"media/clip_{clip_id}.gif"
    gif_path = resolve_within(settings.workspace_dir, gif_rel)
    _, size = render_gif(raw_path, gif_path, start, end, caption_text, settings.max_gif_bytes)
    return store.update_clip_rerendered(
        clip_id,
        local_start_sec=start,
        local_end_sec=end,
        gif_relpath=gif_rel,
        file_size_bytes=size,
        caption_text=caption_text,
        reviewed_by=reviewed_by,
    )
