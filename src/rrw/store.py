"""Git-backed deterministic JSON state store."""

from __future__ import annotations

import copy
import json
import os
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel, Field

from .config import resolve_within
from .errors import ClipNotFoundError, StateCorruptError


def utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


class VideoRecord(BaseModel):
    video_id: str
    show_name: str
    title: str
    channel: str = ""
    url: str
    duration_sec: int = 0
    added_by: str = ""
    created_at: str


class ClipRecord(BaseModel):
    id: int
    video_id: str
    show_name: str
    source_type: str = "youtube"
    source_start_sec: float = 0.0
    source_end_sec: float = 0.0
    raw_clip_relpath: str = ""
    raw_duration_sec: float = 0.0
    local_start_sec: float = 0.0
    local_end_sec: float = 0.0
    gif_relpath: str = ""
    file_size_bytes: int = 0
    render_version: int = 0
    loop_quality_score: int = 0
    rationale: str = ""
    description: str = ""
    reaction_tags: list[str] = Field(default_factory=list)
    show_tags: list[str] = Field(default_factory=list)
    caption_text: str = ""
    status: str = "candidate"
    error_message: str = ""
    submitted_by: str = ""
    reviewed_by: str = ""
    reviewed_at: str = ""
    giphy_id: str = ""
    giphy_url: str = ""
    created_at: str
    updated_at: str


class StateDocument(BaseModel):
    schema_version: int = 1
    next_clip_id: int = 1
    videos: dict[str, VideoRecord] = Field(default_factory=dict)
    clips: list[ClipRecord] = Field(default_factory=list)


class StateStore:
    def __init__(self, state_path: Path) -> None:
        self.state_path = Path(state_path)

    # ---- persistence -------------------------------------------------
    def load(self) -> StateDocument:
        if not self.state_path.exists():
            return StateDocument()
        try:
            raw = self.state_path.read_text(encoding="utf-8")
            return StateDocument.model_validate_json(raw)
        except (OSError, ValueError) as exc:
            raise StateCorruptError(f"Could not load state {self.state_path}: {exc}") from exc

    def save(self, doc: StateDocument) -> None:
        write_json_atomic(self.state_path, doc.model_dump(mode="json"))

    # ---- videos ------------------------------------------------------
    def video_exists(self, video_id: str) -> bool:
        return video_id in self.load().videos

    def get_video(self, video_id: str) -> VideoRecord | None:
        return self.load().videos.get(video_id)

    def upsert_video(
        self,
        video_id: str,
        show_name: str,
        title: str,
        url: str,
        channel: str = "",
        duration_sec: int = 0,
        added_by: str = "",
    ) -> VideoRecord:
        doc = self.load()
        existing = doc.videos.get(video_id)
        if existing:
            rec = existing.model_copy(
                update={
                    "show_name": show_name,
                    "title": title,
                    "url": url,
                    "channel": channel or existing.channel,
                    "duration_sec": duration_sec or existing.duration_sec,
                }
            )
        else:
            rec = VideoRecord(
                video_id=video_id,
                show_name=show_name,
                title=title,
                channel=channel,
                url=url,
                duration_sec=duration_sec,
                added_by=added_by,
                created_at=utc_now(),
            )
        doc.videos[video_id] = rec
        self.save(doc)
        return rec

    # ---- clips -------------------------------------------------------
    def insert_candidate_clip(
        self,
        video_id: str,
        show_name: str,
        source_start_sec: float = 0.0,
        source_end_sec: float = 0.0,
        rationale: str = "",
        source_type: str = "youtube",
        raw_clip_relpath: str = "",
        status: str = "candidate",
        submitted_by: str = "",
        raw_duration_sec: float = 0.0,
        show_tags: list[str] | None = None,
    ) -> ClipRecord:
        doc = self.load()
        now = utc_now()
        clip = ClipRecord(
            id=doc.next_clip_id,
            video_id=video_id,
            show_name=show_name,
            source_type=source_type,
            source_start_sec=source_start_sec,
            source_end_sec=source_end_sec,
            raw_clip_relpath=raw_clip_relpath,
            raw_duration_sec=raw_duration_sec,
            rationale=rationale,
            show_tags=list(show_tags or []),
            status=status,
            submitted_by=submitted_by,
            created_at=now,
            updated_at=now,
        )
        doc.next_clip_id += 1
        doc.clips.append(clip)
        self.save(doc)
        return clip

    def get_clip(self, clip_id: int) -> ClipRecord | None:
        for c in self.load().clips:
            if c.id == clip_id:
                return c
        return None

    def list_clips(
        self,
        status: str | None = None,
        statuses: set[str] | None = None,
        limit: int | None = None,
    ) -> list[ClipRecord]:
        clips = self.load().clips
        if status is not None:
            clips = [c for c in clips if c.status == status]
        if statuses is not None:
            clips = [c for c in clips if c.status in statuses]
        clips = sorted(clips, key=lambda c: c.id)
        return clips[:limit] if limit is not None else clips

    def get_status_counts(self, doc: StateDocument | None = None) -> dict[str, int]:
        counts: dict[str, int] = {}
        loaded = doc if doc is not None else self.load()
        for c in loaded.clips:
            counts[c.status] = counts.get(c.status, 0) + 1
        return counts

    def _mutate(self, clip_id: int, updater: Callable[[ClipRecord], dict[str, Any]]) -> ClipRecord:
        doc = self.load()
        for i, c in enumerate(doc.clips):
            if c.id == clip_id:
                fields = updater(c)
                updated = c.model_copy(update={**fields, "updated_at": utc_now()})
                doc.clips[i] = updated
                self.save(doc)
                return updated
        raise ClipNotFoundError(f"Clip {clip_id} not found")

    def update_clip_rendered(
        self,
        clip_id: int,
        *,
        raw_clip_relpath: str,
        raw_duration_sec: float,
        local_start_sec: float,
        local_end_sec: float,
        gif_relpath: str,
        file_size_bytes: int,
        loop_quality_score: int,
        description: str,
        reaction_tags: list[str],
        show_tags: list[str],
        caption_text: str,
    ) -> ClipRecord:
        return self._mutate(
            clip_id,
            lambda clip: {
                "raw_clip_relpath": raw_clip_relpath,
                "raw_duration_sec": raw_duration_sec,
                "local_start_sec": local_start_sec,
                "local_end_sec": local_end_sec,
                "gif_relpath": gif_relpath,
                "file_size_bytes": file_size_bytes,
                "loop_quality_score": loop_quality_score,
                "description": description,
                "reaction_tags": list(reaction_tags),
                "show_tags": list(show_tags),
                "caption_text": caption_text,
                "render_version": clip.render_version + 1,
                "status": "pending_review",
                "error_message": "",
            },
        )

    def update_clip_rerendered(
        self,
        clip_id: int,
        *,
        local_start_sec: float,
        local_end_sec: float,
        gif_relpath: str,
        file_size_bytes: int,
        caption_text: str,
        reviewed_by: str = "",
    ) -> ClipRecord:
        def _build(clip: ClipRecord) -> dict[str, Any]:
            fields: dict[str, Any] = {
                "local_start_sec": local_start_sec,
                "local_end_sec": local_end_sec,
                "gif_relpath": gif_relpath,
                "file_size_bytes": file_size_bytes,
                "caption_text": caption_text,
                "render_version": clip.render_version + 1,
                "error_message": "",
            }
            if reviewed_by:
                fields["reviewed_by"] = reviewed_by
            return fields

        return self._mutate(clip_id, _build)

    def update_clip_status(
        self,
        clip_id: int,
        *,
        status: str,
        error_message: str | None = None,
        reviewed_by: str | None = None,
        giphy_id: str | None = None,
        giphy_url: str | None = None,
    ) -> ClipRecord:
        def _build(_clip: ClipRecord) -> dict[str, Any]:
            fields: dict[str, Any] = {"status": status}
            if error_message is not None:
                fields["error_message"] = error_message
            if reviewed_by is not None:
                fields["reviewed_by"] = reviewed_by
                fields["reviewed_at"] = utc_now()
            if giphy_id is not None:
                fields["giphy_id"] = giphy_id
            if giphy_url is not None:
                fields["giphy_url"] = giphy_url
            return fields

        return self._mutate(clip_id, _build)

    def reset_failed_clips(self) -> int:
        doc = self.load()
        n = 0
        now = utc_now()
        for i, c in enumerate(doc.clips):
            if c.status == "failed":
                new_status = "uploaded_pending_ai" if c.source_type == "upload" else "candidate"
                doc.clips[i] = c.model_copy(
                    update={"status": new_status, "error_message": "", "updated_at": now}
                )
                n += 1
        if n:
            self.save(doc)
        return n

    def cleanup_processed_raw_files(self, workspace_dir: Path) -> list[str]:
        doc = self.load()
        removed: list[str] = []
        now = utc_now()
        changed = False
        for i, c in enumerate(doc.clips):
            if c.status not in {"approved", "rejected", "published"}:
                continue
            rel = c.raw_clip_relpath or f"raw/clip_{c.id}.mp4"
            path = resolve_within(workspace_dir, rel)
            if path.exists():
                path.unlink()
                removed.append(Path(rel).as_posix())
            if c.raw_clip_relpath:
                doc.clips[i] = c.model_copy(update={"raw_clip_relpath": "", "updated_at": now})
                changed = True
        if changed:
            self.save(doc)
        return removed


def write_json_atomic(path: Path, data: Any) -> None:
    """Atomically write ``data`` as deterministic indented JSON with fsync."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(json.dumps(data, indent=2, sort_keys=True, ensure_ascii=False) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)


# ---- three-way merge ---------------------------------------------------
HUMAN_FIELDS = (
    "reaction_tags",
    "show_tags",
    "caption_text",
    "reviewed_by",
    "reviewed_at",
    "local_start_sec",
    "local_end_sec",
)


def _content_key(clip: dict[str, Any]) -> tuple[Any, ...]:
    return (
        clip.get("video_id"),
        clip.get("source_type"),
        clip.get("source_start_sec"),
        clip.get("source_end_sec"),
    )


def _merge_clip(
    base: dict[str, Any] | None, ours: dict[str, Any], theirs: dict[str, Any]
) -> dict[str, Any]:
    base = base or {}
    if ours == theirs:
        return copy.deepcopy(ours)
    if base and ours == base:
        return copy.deepcopy(theirs)
    if base and theirs == base:
        return copy.deepcopy(ours)
    merged = copy.deepcopy(ours)  # machine fields come from ours
    for f in HUMAN_FIELDS:
        if f in theirs and theirs.get(f) != base.get(f):
            merged[f] = copy.deepcopy(theirs[f])
    if base and ours.get("status") != base.get("status"):
        merged["status"] = ours.get("status")
    else:
        merged["status"] = theirs.get("status", ours.get("status"))
    merged["updated_at"] = max(str(ours.get("updated_at", "")), str(theirs.get("updated_at", "")))
    return merged


def _merge_video(
    base: dict[str, Any] | None, ours: dict[str, Any], theirs: dict[str, Any]
) -> dict[str, Any]:
    if ours == theirs:
        return copy.deepcopy(ours)
    if base is not None and ours == base:
        return copy.deepcopy(theirs)
    return copy.deepcopy(ours)


def merge_states(
    base: dict[str, Any],
    ours: dict[str, Any],
    theirs: dict[str, Any],
    workspace_dir: Path | None = None,
) -> tuple[dict[str, Any], dict[int, int]]:
    """Three-way merge of state documents. Never mutates inputs.

    ``workspace_dir`` (optional) is where ``media/`` and ``raw/`` live, so that
    files of a renumbered clip can be renamed on disk.
    """
    base = copy.deepcopy(base or {})
    ours = copy.deepcopy(ours or {})
    theirs = copy.deepcopy(theirs or {})

    def by_id(doc: dict[str, Any]) -> dict[int, dict[str, Any]]:
        return {int(c["id"]): c for c in doc.get("clips", [])}

    b_clips, o_clips, t_clips = by_id(base), by_id(ours), by_id(theirs)

    all_ids = set(b_clips) | set(o_clips) | set(t_clips)
    next_free = (
        max(
            [max(all_ids, default=0)]
            + [int(d.get("next_clip_id", 1)) - 1 for d in (base, ours, theirs)]
        )
        + 1
    )

    mapping: dict[int, int] = {}
    for cid in sorted(o_clips):
        if cid in b_clips or cid not in t_clips:
            continue
        if _content_key(o_clips[cid]) != _content_key(t_clips[cid]):
            mapping[cid] = next_free
            next_free += 1

    for old, new in mapping.items():
        clip = o_clips.pop(old)
        clip["id"] = new
        for key in ("gif_relpath", "raw_clip_relpath"):
            rel = str(clip.get(key) or "")
            if not rel:
                continue
            new_rel = rel.replace(f"clip_{old}.", f"clip_{new}.")
            if workspace_dir is not None and new_rel != rel:
                src = resolve_within(workspace_dir, rel)
                dst = resolve_within(workspace_dir, new_rel)
                if src.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(src, dst)
            clip[key] = new_rel
        o_clips[new] = clip

    merged_clips: dict[int, dict[str, Any]] = {}
    for cid in set(o_clips) | set(t_clips):
        o, t, b = o_clips.get(cid), t_clips.get(cid), b_clips.get(cid)
        if o is not None and t is not None:
            merged_clips[cid] = _merge_clip(b, o, t)
        elif o is not None:
            merged_clips[cid] = copy.deepcopy(o)
        elif t is not None:
            merged_clips[cid] = copy.deepcopy(t)

    b_vids = base.get("videos", {})
    o_vids = ours.get("videos", {})
    t_vids = theirs.get("videos", {})
    merged_vids: dict[str, dict[str, Any]] = {}
    for vid in set(o_vids) | set(t_vids):
        o_vid, t_vid = o_vids.get(vid), t_vids.get(vid)
        if o_vid is not None and t_vid is not None:
            merged_vids[vid] = _merge_video(b_vids.get(vid), o_vid, t_vid)
        elif o_vid is not None:
            merged_vids[vid] = copy.deepcopy(o_vid)
        elif t_vid is not None:
            merged_vids[vid] = copy.deepcopy(t_vid)

    result: dict[str, Any] = {
        "schema_version": max(int(d.get("schema_version", 1)) for d in (base, ours, theirs)),
        "next_clip_id": max(merged_clips, default=0) + 1,
        "videos": merged_vids,
        "clips": [merged_clips[i] for i in sorted(merged_clips)],
    }
    return result, mapping
