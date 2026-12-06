"""Video discovery, transcript triage and candidate window selection."""

from __future__ import annotations

import json
import logging
import re
import sys
import time
from typing import Any
from urllib.parse import parse_qs, urlparse

from google.genai.errors import APIError
from googleapiclient.errors import HttpError
from pydantic import BaseModel

from .config import Settings, ShowConfig, build_thinking_config, normalize_tags
from .errors import ConfigError, RRWError, ValidationError, YouTubeError
from .extractor import optional_cookies_file
from .process import run_command
from .retry import retry_with_backoff
from .store import StateStore, VideoRecord

log = logging.getLogger(__name__)


class CandidateWindow(BaseModel):
    start_sec: float
    end_sec: float
    rationale: str


class CandidateWindowList(BaseModel):
    candidates: list[CandidateWindow]


_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def extract_youtube_video_id(url: str) -> str:
    parsed = urlparse(url.strip())
    host = (parsed.hostname or "").lower().removeprefix("www.").removeprefix("m.")
    vid = ""
    if host == "youtu.be":
        vid = parsed.path.strip("/").split("/")[0]
    elif host in ("youtube.com", "music.youtube.com"):
        if parsed.path == "/watch":
            vid = (parse_qs(parsed.query).get("v") or [""])[0]
        elif parsed.path.startswith("/shorts/"):
            vid = parsed.path.split("/")[2] if len(parsed.path.split("/")) > 2 else ""
    if not _ID_RE.match(vid):
        raise ValidationError(f"Could not extract a YouTube video id from {url!r}")
    return vid


def parse_iso8601_duration(duration: str) -> int:
    m = re.fullmatch(r"P(?:(\d+)D)?(?:T(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?)?", duration.strip())
    if not m:
        raise ValidationError(f"Invalid ISO 8601 duration: {duration!r}")
    d, h, mi, s = (int(x or 0) for x in m.groups())
    return d * 86400 + h * 3600 + mi * 60 + s


def fetch_transcript(video_id: str) -> list[dict[str, Any]] | None:
    try:
        from youtube_transcript_api import YouTubeTranscriptApi, YouTubeTranscriptApiException

        api = YouTubeTranscriptApi()
        try:
            fetched = api.fetch(video_id, languages=["en", "en-GB", "en-US"])
        except YouTubeTranscriptApiException as exc:
            log.warning("Transcript unavailable for %s: %s", video_id, exc)
            return None
        return [
            {"text": str(s.text), "start": float(s.start), "duration": float(s.duration)}
            for s in fetched
        ]
    except (OSError, RuntimeError, ValueError, ImportError) as exc:
        log.warning("Transcript unavailable for %s: %s", video_id, exc)
        return None


def generate_fallback_windows(duration_sec: int, max_windows: int = 4) -> list[dict[str, Any]]:
    if duration_sec <= 0 or max_windows <= 0:
        return []
    lo, hi = duration_sec * 0.10, duration_sec * 0.85
    span = hi - lo
    length = 15.0
    n = max(1, min(max_windows, int(span // length)))
    windows: list[dict[str, Any]] = []
    for i in range(n):
        start = lo if n == 1 else lo + i * (span - length) / (n - 1)
        start = max(0.0, start)
        end = min(float(duration_sec), start + length)
        if end - start < 1.0:
            continue
        windows.append(
            {
                "start_sec": round(start, 2),
                "end_sec": round(end, 2),
                "rationale": "Evenly spaced fallback window",
            }
        )
    return windows


def _validate_windows(raw: list[CandidateWindow], duration_sec: int) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    for c in raw:
        start = max(0.0, c.start_sec)
        end = c.end_sec
        if duration_sec > 0:
            start, end = min(start, float(duration_sec)), min(end, float(duration_sec))
        length = end - start
        if not (6.0 <= length <= 20.0):
            continue
        overlapping = False
        for k in kept:
            overlap = min(end, float(k["end_sec"])) - max(start, float(k["start_sec"]))
            if overlap > 0.5 * min(length, float(k["end_sec"]) - float(k["start_sec"])):
                overlapping = True
                break
        if overlapping:
            continue
        kept.append(
            {"start_sec": round(start, 2), "end_sec": round(end, 2), "rationale": c.rationale}
        )
        if len(kept) >= 4:
            break
    return kept


def propose_candidate_windows(
    video: VideoRecord, transcript: list[dict[str, Any]] | None, settings: Settings
) -> list[dict[str, Any]]:
    reason = "no transcript available" if not transcript else "GEMINI_API_KEY not set"
    if transcript and settings.gemini_api_key:
        reason = "Gemini returned no valid windows"
        try:
            from google import genai
            from google.genai import types

            lines = "\n".join(f"[{s['start']:.1f}s] {s['text']}" for s in transcript)[:18000]
            prompt = (
                "Below is a timestamped transcript of a clip from the UK TV programme "
                f"'{video.show_name}' titled '{video.title}' ({video.duration_sec} seconds long).\n"
                "Propose up to 4 candidate windows (each 8 to 15 seconds long) containing a funny, "
                "awkward, surprising or otherwise strong reaction moment for a looping GIF. "
                "Give start_sec, end_sec and a short rationale for each.\n\n" + lines
            )
            client = genai.Client(api_key=settings.gemini_api_key)
            # No temperature/top_p/top_k: Gemini 4 models ignore or reject them.
            config = types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=CandidateWindowList,
                thinking_config=build_thinking_config(settings.gemini_thinking_level),
                max_output_tokens=8192,
            )
            response = retry_with_backoff(
                lambda: client.models.generate_content(
                    model=settings.gemini_model, contents=prompt, config=config
                ),
                retryable_exceptions=(APIError, OSError, TimeoutError),
                redact=settings.redact,
            )
            parsed = getattr(response, "parsed", None)
            if isinstance(parsed, CandidateWindowList):
                result = parsed
            else:
                raw_text = response.text
                if not raw_text:
                    raise ValueError("Gemini returned empty window proposal")
                result = CandidateWindowList.model_validate_json(raw_text)
            windows = _validate_windows(result.candidates, video.duration_sec)
            if windows:
                return windows
        except (RRWError, APIError, OSError, ValueError, RuntimeError) as exc:
            reason = "Gemini triage failed: " + settings.redact(str(exc))[:200]
            log.warning("Gemini window triage failed for %s: %s", video.video_id, reason)
    log.warning(
        "::warning::Using evenly spaced fallback windows for %s (%s)", video.video_id, reason
    )
    windows = generate_fallback_windows(video.duration_sec)
    for w in windows:
        w["rationale"] = f"FALLBACK (not AI-chosen): {reason}"
    return windows


def _youtube_client(settings: Settings) -> Any:
    from googleapiclient.discovery import build

    return build("youtube", "v3", developerKey=settings.youtube_api_key, cache_discovery=False)


def _fetch_metadata_ytdlp(url: str, settings: Settings) -> dict[str, Any]:
    if not url.strip().startswith(("https://", "http://")):
        raise ValidationError(f"Unsupported video URL scheme: {url!r}")
    with optional_cookies_file(settings.youtube_cookies_b64) as cookie_path:
        cmd = [
            sys.executable,
            "-m",
            "yt_dlp",
            "--dump-single-json",
            "--no-download",
            "--no-playlist",
        ]
        if cookie_path is not None:
            cmd += ["--cookies", str(cookie_path)]
        cmd += ["--", url]
        proc = run_command(cmd, timeout_sec=60.0, label="yt-dlp metadata")
    if proc.returncode != 0:
        raise YouTubeError(f"yt-dlp metadata failed: {(proc.stderr or proc.stdout).strip()[-500:]}")
    try:
        info = json.loads(proc.stdout)
    except ValueError as exc:
        raise YouTubeError(f"Invalid yt-dlp metadata JSON: {exc}") from exc
    return {
        "title": str(info.get("title", "")),
        "channel": str(info.get("channel") or info.get("uploader") or ""),
        "duration_sec": int(info.get("duration") or 0),
    }


def _create_clips_for_video(
    video: VideoRecord, store: StateStore, settings: Settings, tags: list[str], added_by: str
) -> list[int]:
    transcript = fetch_transcript(video.video_id)
    windows = propose_candidate_windows(video, transcript, settings)
    ids: list[int] = []
    for w in windows:
        clip = store.insert_candidate_clip(
            video_id=video.video_id,
            show_name=video.show_name,
            source_start_sec=float(w["start_sec"]),
            source_end_sec=float(w["end_sec"]),
            rationale=str(w["rationale"]),
            show_tags=tags,
            submitted_by=added_by,
        )
        ids.append(clip.id)
    return ids


def _execute_yt_request(request_obj: Any, settings: Settings) -> dict[str, Any]:
    result = retry_with_backoff(
        request_obj.execute,
        retryable_exceptions=(HttpError, OSError, TimeoutError),
        redact=settings.redact,
    )
    if not isinstance(result, dict):
        raise YouTubeError(f"Unexpected YouTube API response type: {type(result).__name__}")
    return result


def ingest_youtube_url(
    url: str,
    show_name: str,
    store: StateStore,
    settings: Settings,
    default_tags: list[str] | None = None,
    added_by: str = "",
) -> dict[str, Any]:
    video_id = extract_youtube_video_id(url)
    if store.video_exists(video_id):
        return {
            "video_id": video_id,
            "skipped": True,
            "reason": "video already ingested",
            "clip_ids": [],
        }
    if settings.youtube_api_key:
        yt = _youtube_client(settings)
        resp = _execute_yt_request(
            yt.videos().list(part="snippet,contentDetails", id=video_id), settings
        )
        items = resp.get("items", [])
        if not items:
            raise YouTubeError(f"YouTube API returned no video for id {video_id}")
        meta: dict[str, Any] = {
            "title": items[0]["snippet"].get("title", ""),
            "channel": items[0]["snippet"].get("channelTitle", ""),
            "duration_sec": parse_iso8601_duration(
                items[0]["contentDetails"].get("duration", "PT0S")
            ),
        }
    else:
        meta = _fetch_metadata_ytdlp(url, settings)
    tags = normalize_tags(default_tags or [])
    video = store.upsert_video(
        video_id=video_id,
        show_name=show_name,
        title=str(meta["title"]),
        url=f"https://www.youtube.com/watch?v={video_id}",
        channel=str(meta["channel"]),
        duration_sec=int(meta["duration_sec"]),
        added_by=added_by,
    )
    ids = _create_clips_for_video(video, store, settings, tags, added_by)
    return {"video_id": video_id, "skipped": False, "title": video.title, "clip_ids": ids}


def hunt_show(
    show: ShowConfig, limit: int, store: StateStore, settings: Settings, added_by: str = ""
) -> dict[str, Any]:
    if limit <= 0:
        raise ValidationError("limit must be positive")
    if not settings.youtube_api_key:
        raise ConfigError("YOUTUBE_API_KEY is required for keyword search")
    yt = _youtube_client(settings)
    new_ids: list[str] = []
    for query in show.search_queries:
        if len(new_ids) >= limit:
            break
        resp = _execute_yt_request(
            yt.search().list(
                q=query, part="id", type="video", maxResults=min(50, max(limit * 3, 10))
            ),
            settings,
        )
        for item in resp.get("items", []):
            vid = (item.get("id") or {}).get("videoId")
            if vid and vid not in new_ids and not store.video_exists(vid):
                new_ids.append(vid)
                if len(new_ids) >= limit:
                    break
        if settings.request_delay_sec > 0:
            time.sleep(settings.request_delay_sec)

    clip_ids: list[int] = []
    videos_added: list[str] = []
    if new_ids:
        resp = _execute_yt_request(
            yt.videos().list(part="snippet,contentDetails", id=",".join(new_ids)),
            settings,
        )
        tags = normalize_tags(show.default_tags)
        for item in resp.get("items", []):
            vid = str(item["id"])
            video = store.upsert_video(
                video_id=vid,
                show_name=show.name,
                title=item["snippet"].get("title", ""),
                url=f"https://www.youtube.com/watch?v={vid}",
                channel=item["snippet"].get("channelTitle", ""),
                duration_sec=parse_iso8601_duration(item["contentDetails"].get("duration", "PT0S")),
                added_by=added_by,
            )
            videos_added.append(vid)
            clip_ids += _create_clips_for_video(video, store, settings, tags, added_by)
    return {"show": show.name, "videos_added": videos_added, "clip_ids": clip_ids}


def hunt_custom_query(
    show_name: str,
    query: str,
    limit: int,
    store: StateStore,
    settings: Settings,
    default_tags: list[str] | None = None,
    added_by: str = "",
) -> dict[str, Any]:
    show = ShowConfig(
        name=show_name,
        search_queries=[query],
        default_tags=normalize_tags(default_tags or []),
    )
    return hunt_show(show, limit, store, settings, added_by=added_by)
