"""Typer CLI for Re-Really Wilding."""
from __future__ import annotations

import json
import logging
from pathlib import Path

import typer

from .config import Settings, ShowConfig, ensure_workspace, load_shows, parse_tag_csv
from .store import StateStore, write_json_atomic, merge_states

app = typer.Typer(help="Re-Really Wilding CI & Local CLI")


@app.callback()
def _main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")


def _fail(msg: str) -> "typer.Exit":
    typer.echo(f"error: {msg}", err=True)
    return typer.Exit(code=1)


def _ctx() -> tuple[Settings, StateStore]:
    settings = Settings.from_env()
    ensure_workspace(settings)
    return settings, StateStore(settings.state_path)


@app.command()
def hunt(
    mode: str = typer.Option("show", help="show | custom | url"),
    show: str = typer.Option("", help="Show name (from shows.json for mode=show; label otherwise)"),
    query: str = typer.Option("", help="Search query for mode=custom"),
    url: str = typer.Option("", help="YouTube URL for mode=url"),
    default_tags: str = typer.Option("", help="Comma-separated default show tags"),
    limit: int = typer.Option(3, help="Max new videos"),
    triggered_by: str = typer.Option("", help="GitHub username that triggered the run"),
) -> None:
    """Discover videos and create candidate clips."""
    from .discover import hunt_custom_query, hunt_show, ingest_youtube_url

    settings, store = _ctx()
    tags = parse_tag_csv(default_tags)
    try:
        if mode == "show":
            if not show:
                raise _fail("--show is required for mode=show")
            shows = {s.name.lower(): s for s in load_shows(settings.shows_config_path)}
            cfg = shows.get(show.lower())
            if cfg is None:
                raise _fail(f"Unknown show {show!r}. Known: {', '.join(s.name for s in shows.values())}")
            if tags:
                cfg = ShowConfig(name=cfg.name, search_queries=cfg.search_queries, default_tags=tags)
            result = hunt_show(cfg, limit, store, settings, added_by=triggered_by)
        elif mode == "custom":
            if not query:
                raise _fail("--query is required for mode=custom")
            result = hunt_custom_query(show or "Custom", query, limit, store, settings, tags, triggered_by)
        elif mode == "url":
            if not url:
                raise _fail("--url is required for mode=url")
            result = ingest_youtube_url(url, show or "Custom", store, settings, tags, triggered_by)
        else:
            raise _fail(f"Unknown mode {mode!r}; use show, custom or url")
    except typer.Exit:
        raise
    except Exception as exc:
        raise _fail(str(exc))
    typer.echo(json.dumps(result, indent=2))


@app.command()
def render(
    limit: int = typer.Option(5, help="Max clips to render"),
    retry_failed: bool = typer.Option(False, "--retry-failed", help="Reset failed clips first"),
) -> None:
    """Download, analyse and render pending clips."""
    from .extractor import render_batch
    from .gif_maker import check_ffmpeg_available

    settings, store = _ctx()
    try:
        check_ffmpeg_available()
        if retry_failed:
            typer.echo(f"Reset {store.reset_failed_clips()} failed clip(s)")
        result = render_batch(store, settings, limit=limit)
    except Exception as exc:
        raise _fail(str(exc))
    typer.echo(json.dumps(result, indent=2))


@app.command()
def rerender(
    clip_id: int = typer.Option(..., "--clip-id"),
    start: float = typer.Option(..., "--start"),
    end: float = typer.Option(..., "--end"),
    caption: str = typer.Option("", "--caption"),
    triggered_by: str = typer.Option("", "--triggered-by"),
) -> None:
    """Re-render one clip with new trim bounds and caption."""
    from .extractor import rerender_single_clip

    settings, store = _ctx()
    try:
        clip = rerender_single_clip(store, settings, clip_id, start, end, caption, triggered_by)
    except Exception as exc:
        raise _fail(str(exc))
    typer.echo(json.dumps({"clip_id": clip.id, "render_version": clip.render_version, "gif": clip.gif_relpath}))


@app.command()
def publish(
    live: bool = typer.Option(False, "--live/--dry-run", help="Upload to GIPHY (default: dry run)"),
    export_tenor: bool = typer.Option(False, "--export-tenor", help="Write the Tenor manual upload pack"),
    max_uploads: int = typer.Option(10, "--max-uploads", help="Stop after this many successful uploads"),
) -> None:
    """Publish approved clips to GIPHY (or preview) and/or stage for Tenor."""
    from .publisher import GiphyRateLimitError, export_tenor_staging, publish_clip_to_giphy

    settings, store = _ctx()
    doc = store.load()
    approved = store.list_clips(status="approved")
    uploaded = 0
    failures = 0
    try:
        for clip in approved:
            if live and uploaded >= max_uploads:
                break
            try:
                res = publish_clip_to_giphy(
                    clip, doc.videos.get(clip.video_id), settings, dry_run=not live, store=store
                )
            except GiphyRateLimitError:
                raise
            except Exception as exc:
                failures += 1
                typer.echo(f"clip {clip.id} failed: {settings.redact(str(exc))}", err=True)
                if failures >= 3:
                    typer.echo("Stopping after 3 failures.", err=True)
                    break
                continue
            typer.echo(json.dumps(res))
            if live:
                uploaded += 1
    except GiphyRateLimitError as exc:
        typer.echo(f"Stopping: {exc}")
    if live:
        remaining = len(store.list_clips(status="approved"))
        typer.echo(f"Uploaded {uploaded}; {remaining} clip(s) remain approved.")
    if export_tenor:
        clips = store.list_clips(statuses={"approved", "published"})
        typer.echo(json.dumps(export_tenor_staging(clips, store.load().videos, settings)))
    if failures:
        raise typer.Exit(code=1)


@app.command("cleanup-raw")
def cleanup_raw() -> None:
    """Delete raw MP4s of approved/rejected/published clips."""
    settings, store = _ctx()
    removed = store.cleanup_processed_raw_files(settings.workspace_dir)
    for rel in removed:
        typer.echo(f"removed {rel}")
    typer.echo(f"{len(removed)} file(s) removed")


@app.command()
def status() -> None:
    """Print counts of videos and clips by status."""
    settings, store = _ctx()
    doc = store.load()
    typer.echo(json.dumps({"videos": len(doc.videos), "clips": store.get_status_counts()}, indent=2))


def _read_json(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise _fail(f"cannot read {path}: {exc}")
    if not isinstance(data, dict) or not isinstance(data.get("clips", []), list):
        raise _fail(f"{path} is not a valid state document")
    return data


@app.command("merge-state")
def merge_state(
    base: Path = typer.Option(..., "--base"),
    ours: Path = typer.Option(..., "--ours"),
    theirs: Path = typer.Option(..., "--theirs"),
    out: Path = typer.Option(..., "--out"),
    workspace: Path = typer.Option(None, "--workspace", help="Folder holding media/ and raw/ of --ours (default: its parent)"),
) -> None:
    """Three-way merge of state.json files."""
    b, o, t = _read_json(base), _read_json(ours), _read_json(theirs)
    try:
        merged, mapping = merge_states(b, o, t, workspace_dir=Path(workspace) if workspace else Path(ours).resolve().parent)
    except Exception as exc:
        raise _fail(f"merge failed: {exc}")
    write_json_atomic(out, merged)
    typer.echo(f"merged {len(merged['clips'])} clip(s) into {out}")
    if mapping:
        typer.echo("renumbered: " + json.dumps({str(k): v for k, v in mapping.items()}))


if __name__ == "__main__":  # pragma: no cover
    app()

