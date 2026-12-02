"""GIPHY publishing and Tenor manual-upload staging."""
from __future__ import annotations

import csv
import json
import shutil
from pathlib import Path

import httpx

from .config import Settings, normalize_tags
from .retry import is_transient_http_status, retry_with_backoff
from .store import ClipRecord, StateStore, VideoRecord

GIPHY_UPLOAD_URL = "https://upload.giphy.com/v1/gifs"


class GiphyRateLimitError(Exception):
    """HTTP 429 from GIPHY: stop uploading, leave the rest approved."""


class GiphyTransientError(Exception):
    """Retryable 5xx from GIPHY."""


def build_giphy_fields(clip: ClipRecord, video: VideoRecord | None, settings: Settings) -> dict[str, str]:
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
) -> dict:
    gif_path = settings.workspace_dir / clip.gif_relpath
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
        raise RuntimeError("GIPHY_API_KEY is required for live uploads")
    if not clip.gif_relpath or not gif_path.exists():
        raise FileNotFoundError(f"GIF for clip {clip.id} not found at {gif_path}")
    store = store or StateStore(settings.state_path)
    own_client = client is None
    http = client or httpx.Client(timeout=120.0)

    def _post() -> dict:
        with gif_path.open("rb") as fh:
            resp = http.post(GIPHY_UPLOAD_URL, data=fields, files={"file": (gif_path.name, fh, "image/gif")})
        if resp.status_code == 429:
            raise GiphyRateLimitError("GIPHY rate limit reached (HTTP 429)")
        if is_transient_http_status(resp.status_code):
            raise GiphyTransientError(f"GIPHY transient error HTTP {resp.status_code}")
        resp.raise_for_status()
        return resp.json()

    try:
        payload = retry_with_backoff(_post, retryable_exceptions=(GiphyTransientError, httpx.TransportError))
    finally:
        if own_client:
            http.close()
    giphy_id = str((payload.get("data") or {}).get("id") or "")
    if not giphy_id:
        raise RuntimeError(f"GIPHY response had no data.id: {payload}")
    giphy_url = f"https://giphy.com/gifs/{giphy_id}"
    store.update_clip_status(clip.id, status="published", giphy_id=giphy_id, giphy_url=giphy_url)
    return {"dry_run": False, "clip_id": clip.id, "giphy_id": giphy_id, "giphy_url": giphy_url}


def export_tenor_staging(
    clips: list[ClipRecord], videos_by_id: dict[str, VideoRecord], settings: Settings
) -> dict:
    pack = settings.exports_dir / "tenor_upload_pack"
    pack.mkdir(parents=True, exist_ok=True)
    entries = []
    for clip in clips:
        src = settings.workspace_dir / clip.gif_relpath
        if not clip.gif_relpath or not src.exists():
            continue
        dest_name = f"clip_{clip.id}.gif"
        shutil.copyfile(src, pack / dest_name)
        video = videos_by_id.get(clip.video_id)
        tags = normalize_tags(list(clip.reaction_tags) + list(clip.show_tags))
        entries.append({
            "clip_id": clip.id,
            "file": dest_name,
            "tags": tags,
            "show_name": clip.show_name,
            "caption": clip.caption_text,
            "description": clip.description,
            "source_url": video.url if video else "",
        })
    (pack / "manifest.json").write_text(json.dumps(entries, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    with (pack / "tags.csv").open("w", encoding="utf-8", newline="") as fh:
        writer = csv.writer(fh)
        writer.writerow(["clip_id", "file", "tags"])
        for e in entries:
            writer.writerow([e["clip_id"], e["file"], ", ".join(e["tags"])])
    return {"directory": str(pack), "count": len(entries)}
