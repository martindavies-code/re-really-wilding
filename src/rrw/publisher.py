"""GIPHY publishing and Tenor manual-upload staging."""

from __future__ import annotations

import contextlib
import csv
import os
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx

from .config import Settings, normalize_tags, resolve_within
from .errors import (
    ConfigError,
    GiphyError,
    GiphyRateLimitError,
    GiphyTransientError,
    MediaMissingError,
)
from .retry import is_transient_http_status, retry_with_backoff
from .store import ClipRecord, StateStore, VideoRecord, write_json_atomic

GIPHY_UPLOAD_URL = "https://upload.giphy.com/v1/gifs"

__all__ = [
    "GIPHY_UPLOAD_URL",
    "GiphyError",
    "GiphyRateLimitError",
    "GiphyTransientError",
    "build_giphy_fields",
    "export_tenor_staging",
    "publish_clip_to_giphy",
]


def _safe_csv_cell(value: str) -> str:
    if value and value[0] in ("=", "+", "-", "@"):
        return "'" + value
    return value


def build_giphy_fields(
    clip: ClipRecord, video: VideoRecord | None, settings: Settings
) -> dict[str, str]:
    tags = normalize_tags(list(clip.reaction_tags) + list(clip.show_tags))
    fields = {"api_key": settings.giphy_api_key, "tags": ", ".join(tags)}
    if video is not None and video.url:
        fields["source_post_url"] = video.url
    if settings.giphy_username.strip():
        fields["username"] = settings.giphy_username.strip()
    return fields  # never includes "rating"


def publish_clip_to_giphy(
    clip: ClipRecord,
    video: VideoRecord | None,
    settings: Settings,
    dry_run: bool = True,
    client: httpx.Client | None = None,
    store: StateStore | None = None,
) -> dict[str, Any]:
    if not clip.gif_relpath:
        raise MediaMissingError(f"GIF path missing for clip {clip.id}")
    gif_path = resolve_within(settings.workspace_dir, clip.gif_relpath)
    fields = build_giphy_fields(clip, video, settings)
    if dry_run:
        redacted = {**fields, "api_key": "***REDACTED***" if fields.get("api_key") else ""}
        return {
            "dry_run": True,
            "clip_id": clip.id,
            "endpoint": GIPHY_UPLOAD_URL,
            "file": str(gif_path),
            "fields": redacted,
        }
    if not settings.giphy_api_key:
        raise ConfigError("GIPHY_API_KEY is required for live uploads")
    if not gif_path.exists():
        raise MediaMissingError(f"GIF for clip {clip.id} not found at {gif_path}")
    store = store or StateStore(settings.state_path)

    with contextlib.ExitStack() as stack:
        http = client if client is not None else stack.enter_context(httpx.Client(timeout=120.0))

        def _post() -> dict[str, Any]:
            with gif_path.open("rb") as fh:
                resp = http.post(
                    GIPHY_UPLOAD_URL,
                    data=fields,
                    files={"file": (gif_path.name, fh, "image/gif")},
                )
            if resp.status_code == 429:
                raise GiphyRateLimitError("GIPHY rate limit reached (HTTP 429)")
            if is_transient_http_status(resp.status_code):
                raise GiphyTransientError(f"GIPHY transient error HTTP {resp.status_code}")
            resp.raise_for_status()
            parsed = resp.json()
            if not isinstance(parsed, dict):
                raise GiphyError(f"GIPHY returned unexpected payload type: {type(parsed).__name__}")
            return parsed

        payload = retry_with_backoff(
            _post,
            retryable_exceptions=(GiphyTransientError, httpx.TransportError),
            redact=settings.redact,
        )

    giphy_id = str((payload.get("data") or {}).get("id") or "")
    if not giphy_id:
        raise GiphyError(f"GIPHY response had no data.id: {payload}")
    giphy_url = f"https://giphy.com/gifs/{giphy_id}"
    store.update_clip_status(clip.id, status="published", giphy_id=giphy_id, giphy_url=giphy_url)
    return {"dry_run": False, "clip_id": clip.id, "giphy_id": giphy_id, "giphy_url": giphy_url}


def export_tenor_staging(
    clips: list[ClipRecord], videos_by_id: dict[str, VideoRecord], settings: Settings
) -> dict[str, Any]:
    pack = settings.exports_dir / "tenor_upload_pack"
    pack.mkdir(parents=True, exist_ok=True)
    entries: list[dict[str, Any]] = []
    for clip in clips:
        if not clip.gif_relpath:
            continue
        src = resolve_within(settings.workspace_dir, clip.gif_relpath)
        if not src.exists():
            continue
        dest_name = f"clip_{clip.id}.gif"
        shutil.copyfile(src, pack / dest_name)
        video = videos_by_id.get(clip.video_id)
        tags = normalize_tags(list(clip.reaction_tags) + list(clip.show_tags))
        entries.append(
            {
                "clip_id": clip.id,
                "file": dest_name,
                "tags": tags,
                "show_name": clip.show_name,
                "caption": clip.caption_text,
                "description": clip.description,
                "source_url": video.url if video else "",
            }
        )
    write_json_atomic(pack / "manifest.json", entries)

    csv_target = pack / "tags.csv"
    tmp_csv: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="",
            dir=pack,
            prefix=".tags.csv.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_csv = Path(fh.name)
            writer = csv.writer(fh)
            writer.writerow(["clip_id", "file", "tags"])
            for e in entries:
                entry_tags: list[str] = e["tags"]
                writer.writerow([e["clip_id"], e["file"], _safe_csv_cell(", ".join(entry_tags))])
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_csv, csv_target)
        tmp_csv = None
    finally:
        if tmp_csv is not None and tmp_csv.exists():
            tmp_csv.unlink(missing_ok=True)
    return {"directory": str(pack), "count": len(entries)}
