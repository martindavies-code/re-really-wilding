from __future__ import annotations

import copy
import csv
import json
import subprocess
from pathlib import Path

import pytest

from rrw import extractor
from rrw.config import Settings, load_shows, normalize_tags, parse_tag_csv
from rrw.discover import (
    extract_youtube_video_id,
    fetch_transcript,
    generate_fallback_windows,
    parse_iso8601_duration,
)
from rrw.extractor import ClipAnalysis, clamp_clip_bounds, render_batch, rerender_single_clip
from rrw.gif_maker import render_gif
from rrw.publisher import export_tenor_staging, publish_clip_to_giphy
from rrw.store import ClipRecord, StateStore, VideoRecord, merge_states

REPO = Path(__file__).resolve().parent.parent
NOW = "2026-01-01T00:00:00Z"


def make_mp4(path: Path, seconds: int = 5) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [
            "ffmpeg",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"testsrc=duration={seconds}:size=320x240:rate=25",
            "-pix_fmt",
            "yuv420p",
            str(path),
        ],
        check=True,
        capture_output=True,
    )
    return path


def add_video(store: StateStore, vid: str = "abcdefghijk") -> VideoRecord:
    return store.upsert_video(
        video_id=vid, show_name="Test Show", title="T", url=f"https://www.youtube.com/watch?v={vid}"
    )


# ---------------------------------------------------------------- 1
def test_state_store_lifecycle_and_cleanup(tmp_path):
    ws = tmp_path / "ws"
    store = StateStore(ws / "state.json")
    assert store.load().clips == [] and store.load().next_clip_id == 1
    add_video(store)
    add_video(store)
    assert len(store.load().videos) == 1 and store.video_exists("abcdefghijk")
    assert store.get_video("nope") is None

    ids = [
        store.insert_candidate_clip("abcdefghijk", "Test Show", i, i + 10).id for i in range(1, 6)
    ]
    assert ids == [1, 2, 3, 4, 5]
    assert store.load().next_clip_id == 6
    store.save(store.load())
    assert json.loads((ws / "state.json").read_text(encoding="utf-8"))["next_clip_id"] == 6

    rec = store.update_clip_rendered(
        1,
        raw_clip_relpath="raw/clip_1.mp4",
        raw_duration_sec=10.0,
        local_start_sec=1.0,
        local_end_sec=3.0,
        gif_relpath="media/clip_1.gif",
        file_size_bytes=100,
        loop_quality_score=8,
        description="d",
        reaction_tags=["what"],
        show_tags=["x"],
        caption_text="hi",
    )
    assert rec.status == "pending_review" and rec.render_version == 1
    re = store.update_clip_rerendered(
        1,
        local_start_sec=2.0,
        local_end_sec=4.0,
        gif_relpath="media/clip_1.gif",
        file_size_bytes=90,
        caption_text="yo",
        reviewed_by="alice",
    )
    assert re.render_version == 2 and re.reviewed_by == "alice" and re.status == "pending_review"

    counts = store.get_status_counts()
    assert counts == {"pending_review": 1, "candidate": 4}
    assert len(store.list_clips(statuses={"candidate"}, limit=2)) == 2

    # failed reset: youtube -> candidate, upload -> uploaded_pending_ai
    store.update_clip_status(2, status="failed", error_message="boom")
    doc = store.load()
    doc.clips[2] = doc.clips[2].model_copy(update={"source_type": "upload"})
    store.save(doc)
    store.update_clip_status(3, status="failed", error_message="boom")
    assert store.reset_failed_clips() == 2
    assert store.get_clip(2).status == "candidate" and store.get_clip(2).error_message == ""
    assert store.get_clip(3).status == "uploaded_pending_ai"

    # cleanup: only approved/rejected/published lose raw files
    statuses = {1: "approved", 2: "rejected", 3: "published", 4: "candidate", 5: "pending_review"}
    for cid, st in statuses.items():
        (ws / "raw").mkdir(parents=True, exist_ok=True)
        (ws / "raw" / f"clip_{cid}.mp4").write_bytes(b"x")
        store.update_clip_status(cid, status=st)
        doc = store.load()
        doc.clips[cid - 1] = doc.clips[cid - 1].model_copy(
            update={"raw_clip_relpath": f"raw/clip_{cid}.mp4"}
        )
        store.save(doc)
    removed = store.cleanup_processed_raw_files(ws)
    assert sorted(removed) == ["raw/clip_1.mp4", "raw/clip_2.mp4", "raw/clip_3.mp4"]
    assert not (ws / "raw" / "clip_1.mp4").exists()
    assert (ws / "raw" / "clip_4.mp4").exists() and (ws / "raw" / "clip_5.mp4").exists()
    assert store.get_clip(1).raw_clip_relpath == "" and store.get_clip(4).raw_clip_relpath


# ---------------------------------------------------------------- 2
def test_iso8601_url_tags_and_bounds():
    assert parse_iso8601_duration("PT1H2M3S") == 3723
    assert parse_iso8601_duration("PT5M") == 300
    assert parse_iso8601_duration("PT45S") == 45
    vid = "dQw4w9WgXcQ"
    assert extract_youtube_video_id(f"https://www.youtube.com/watch?v={vid}&t=3") == vid
    assert extract_youtube_video_id(f"https://youtu.be/{vid}?si=x") == vid
    assert extract_youtube_video_id(f"https://www.youtube.com/shorts/{vid}") == vid
    with pytest.raises(ValueError):
        extract_youtube_video_id("https://example.com/x")
    assert normalize_tags([" #Oh   Dear ", "oh dear", "", "#", "WHAT"]) == ["oh dear", "what"]
    assert parse_tag_csv("#A b, a  b,,C") == ["a b", "c"]
    assert clamp_clip_bounds(1.0, 2.0, 10.0) == (1.0, 2.5)
    assert clamp_clip_bounds(1.0, 9.0, 10.0) == (1.0, 6.0)
    assert clamp_clip_bounds(-3.0, 0.5, 10.0) == (0.0, 1.5)
    assert clamp_clip_bounds(9.8, 12.0, 10.0) == (8.5, 10.0)
    s, e = clamp_clip_bounds(0.0, 5.0, 1.0)
    assert (s, e) == (0.0, 1.0)


# ---------------------------------------------------------------- 3
def test_transcript_v1_mock_and_fallback(monkeypatch):
    from youtube_transcript_api import YouTubeTranscriptApi

    class Snip:
        def __init__(self, text, start, duration):
            self.text, self.start, self.duration = text, start, duration

    def fake_fetch(self, video_id, languages=("en",)):
        assert "en-GB" in languages
        return [Snip("hello", 1, 2), Snip("world", 3.5, 1)]

    monkeypatch.setattr(YouTubeTranscriptApi, "fetch", fake_fetch)
    assert fetch_transcript("abc") == [
        {"text": "hello", "start": 1.0, "duration": 2.0},
        {"text": "world", "start": 3.5, "duration": 1.0},
    ]

    def boom(self, *a, **k):
        raise RuntimeError("no transcript")

    monkeypatch.setattr(YouTubeTranscriptApi, "fetch", boom)
    assert fetch_transcript("abc") is None

    from rrw.discover import propose_candidate_windows

    video = VideoRecord(
        video_id="abcdefghijk", show_name="S", title="T", url="u", duration_sec=600, created_at=NOW
    )
    wins = propose_candidate_windows(video, None, Settings(gemini_api_key="k"))
    assert [(w["start_sec"], w["end_sec"]) for w in wins] == [
        (w["start_sec"], w["end_sec"]) for w in generate_fallback_windows(600)
    ]
    assert all(w["rationale"].startswith("FALLBACK") for w in wins)
    assert 1 <= len(wins) <= 4
    for w in wins:
        assert (
            60 <= w["start_sec"]
            and w["end_sec"] <= 600 * 0.85 + 15
            and w["end_sec"] - w["start_sec"] == 15
        )


# ---------------------------------------------------------------- 4
def test_gif_maker_real_ffmpeg(tmp_path):
    mp4 = make_mp4(tmp_path / "src.mp4")
    out = tmp_path / "out" / "a.gif"
    path, size = render_gif(mp4, out, 0.5, 2.5)
    assert path == out and size == out.stat().st_size and out.read_bytes()[:6] == b"GIF89a"
    assert not list(out.parent.glob("*.tmp.gif"))

    out2 = tmp_path / "out" / "b.gif"
    _, size2 = render_gif(mp4, out2, 0.5, 2.5, caption_text='Oh dear: "to me, to you!"')
    assert out2.read_bytes()[:6] == b"GIF89a" and size2 > 0

    # atomic replace of an existing file
    out.write_bytes(b"old")
    render_gif(mp4, out, 0.5, 1.5)
    assert out.read_bytes()[:6] == b"GIF89a"

    # tight cap: ladder falls through to smallest rung, still a valid GIF
    out3 = tmp_path / "out" / "c.gif"
    _, size3 = render_gif(mp4, out3, 0.5, 2.5, max_bytes=1)
    _, size_full = render_gif(mp4, tmp_path / "out" / "d.gif", 0.5, 2.5)
    assert out3.read_bytes()[:6] == b"GIF89a" and size3 < size_full
    with pytest.raises(ValueError):
        render_gif(mp4, out, 2.0, 1.0)


# ---------------------------------------------------------------- 5
def test_render_uploaded_clip_and_rerender_end_to_end(tmp_path, monkeypatch):
    settings = Settings(
        workspace_dir=tmp_path, request_delay_sec=0, shows_config_path=REPO / "site" / "shows.json"
    )
    make_mp4(tmp_path / "raw" / "clip_1.mp4")
    store = StateStore(settings.state_path)
    add_video(store, "upload00001")
    store.insert_candidate_clip(
        "upload00001",
        "Test Show",
        source_type="upload",
        raw_clip_relpath="raw/clip_1.mp4",
        status="uploaded_pending_ai",
        submitted_by="bob",
    )

    def no_download(*a, **k):
        raise AssertionError("yt-dlp must not be called for uploads")

    monkeypatch.setattr(extractor, "download_segment", no_download)
    monkeypatch.setattr(
        extractor,
        "analyse_segment_with_gemini",
        lambda *a, **k: ClipAnalysis(
            local_start_sec=0.5,
            local_end_sec=3.0,
            loop_quality_score=7,
            description="desc",
            reaction_tags=["what", "nope"],
            show_tags=["test"],
            suggested_caption="Well then",
        ),
    )
    result = render_batch(store, settings, limit=5)
    assert result["rendered"] == [1] and result["failed"] == []
    clip = store.get_clip(1)
    assert clip.status == "pending_review" and clip.render_version == 1
    gif = tmp_path / "media" / "clip_1.gif"
    assert gif.read_bytes()[:6] == b"GIF89a" and clip.gif_relpath == "media/clip_1.gif"
    assert clip.raw_duration_sec == pytest.approx(5.0, abs=0.2)

    new = rerender_single_clip(store, settings, 1, 1.0, 2.2, "New caption", reviewed_by="alice")
    assert new.render_version == 2 and new.caption_text == "New caption"
    assert new.local_start_sec == 1.0 and new.local_end_sec == 2.2 and new.reviewed_by == "alice"
    assert gif.read_bytes()[:6] == b"GIF89a"
    with pytest.raises(ValueError):
        rerender_single_clip(store, settings, 1, 1.0, 1.2, "")

    # failures are recorded, batch continues
    store.insert_candidate_clip(
        "upload00001",
        "Test Show",
        source_type="upload",
        raw_clip_relpath="raw/missing.mp4",
        status="uploaded_pending_ai",
    )
    res = render_batch(store, settings)
    assert (
        res["failed"] == [2]
        and store.get_clip(2).status == "failed"
        and store.get_clip(2).error_message
    )


# ---------------------------------------------------------------- 6
def test_publish_dry_run_and_tenor_staging(tmp_path):
    settings = Settings(workspace_dir=tmp_path, giphy_api_key="SECRET", giphy_username="")
    store = StateStore(settings.state_path)
    video = add_video(store)
    store.insert_candidate_clip(video.video_id, "Test Show")
    store.update_clip_rendered(
        1,
        raw_clip_relpath="raw/clip_1.mp4",
        raw_duration_sec=5,
        local_start_sec=0,
        local_end_sec=2,
        gif_relpath="media/clip_1.gif",
        file_size_bytes=10,
        loop_quality_score=5,
        description="d",
        reaction_tags=["Oh Dear", "what"],
        show_tags=["bbc", "what"],
        caption_text="c",
    )
    store.update_clip_status(1, status="approved")
    (tmp_path / "media").mkdir(exist_ok=True)
    (tmp_path / "media" / "clip_1.gif").write_bytes(b"GIF89a-fake")
    clip = store.get_clip(1)

    res = publish_clip_to_giphy(clip, video, settings, dry_run=True)
    assert res["dry_run"] is True
    assert res["fields"]["tags"] == "oh dear, what, bbc"
    assert "rating" not in res["fields"] and "username" not in res["fields"]
    assert "SECRET" not in json.dumps(res)
    assert store.get_clip(1).status == "approved"

    settings2 = settings.model_copy(update={"giphy_username": "chan"})
    assert publish_clip_to_giphy(clip, video, settings2)["fields"]["username"] == "chan"

    out = export_tenor_staging([clip], {video.video_id: video}, settings)
    pack = Path(out["directory"])
    manifest = json.loads((pack / "manifest.json").read_text(encoding="utf-8"))
    assert out["count"] == 1 and manifest[0]["tags"] == ["oh dear", "what", "bbc"]
    assert (pack / "clip_1.gif").exists()
    rows = list(csv.reader((pack / "tags.csv").open(encoding="utf-8")))
    assert rows[0] == ["clip_id", "file", "tags"] and rows[1][2] == "oh dear, what, bbc"


# ---------------------------------------------------------------- 7
def _clip(cid, **kw) -> dict:
    base = ClipRecord(
        id=cid,
        video_id="vid",
        show_name="S",
        source_start_sec=float(cid),
        source_end_sec=float(cid) + 10,
        created_at=NOW,
        updated_at=NOW,
        status="pending_review",
    ).model_dump(mode="json")
    base.update(kw)
    return base


def _doc(*clips) -> dict:
    return {
        "schema_version": 1,
        "next_clip_id": max((c["id"] for c in clips), default=0) + 1,
        "videos": {},
        "clips": list(clips),
    }


def test_merge_states(tmp_path):
    # browser-only tag edit preserved while the job renders a different clip
    base = _doc(_clip(1), _clip(2, status="candidate"))
    ours = _doc(
        _clip(1),
        _clip(2, status="pending_review", gif_relpath="media/clip_2.gif", file_size_bytes=5),
    )
    theirs = _doc(
        _clip(1, reaction_tags=["what"], updated_at="2026-02-01T00:00:00Z"),
        _clip(2, status="candidate"),
    )
    snap = copy.deepcopy((base, ours, theirs))
    merged, mapping = merge_states(base, ours, theirs)
    assert (base, ours, theirs) == snap and mapping == {}
    by = {c["id"]: c for c in merged["clips"]}
    assert by[1]["reaction_tags"] == ["what"]
    assert by[2]["status"] == "pending_review" and by[2]["gif_relpath"] == "media/clip_2.gif"
    assert merged["next_clip_id"] == 3

    # both edit the same clip: human fields from theirs, machine from ours
    base = _doc(_clip(1, status="approved"))
    ours = _doc(
        _clip(
            1,
            status="published",
            giphy_id="g1",
            giphy_url="u",
            reaction_tags=["old"],
            render_version=3,
        )
    )
    theirs = _doc(
        _clip(
            1, status="approved", reaction_tags=["new"], caption_text="edited", reviewed_by="alice"
        )
    )
    c = merge_states(base, ours, theirs)[0]["clips"][0]
    assert c["status"] == "published" and c["giphy_id"] == "g1" and c["render_version"] == 3
    assert (
        c["reaction_tags"] == ["new"]
        and c["caption_text"] == "edited"
        and c["reviewed_by"] == "alice"
    )

    # status only moved by the browser -> theirs
    base = _doc(_clip(1, status="pending_review"))
    ours = _doc(_clip(1, status="pending_review", file_size_bytes=9))
    theirs = _doc(_clip(1, status="rejected"))
    c = merge_states(base, ours, theirs)[0]["clips"][0]
    assert c["status"] == "rejected" and c["file_size_bytes"] == 9

    # id collision: job clip renumbered, files renamed
    ws = tmp_path / "ws"
    (ws / "media").mkdir(parents=True)
    (ws / "raw").mkdir()
    (ws / "media" / "clip_2.gif").write_bytes(b"ours-gif")
    (ws / "raw" / "clip_2.mp4").write_bytes(b"ours-mp4")
    base = _doc(_clip(1))
    mine = _clip(
        2, video_id="job-vid", gif_relpath="media/clip_2.gif", raw_clip_relpath="raw/clip_2.mp4"
    )
    ours = _doc(_clip(1), mine)
    theirs = _doc(_clip(1), _clip(2, video_id="browser-vid"))
    snap = copy.deepcopy((base, ours, theirs))
    merged, mapping = merge_states(base, ours, theirs, workspace_dir=ws)
    assert (base, ours, theirs) == snap
    assert mapping == {2: 3}
    by = {c["id"]: c for c in merged["clips"]}
    assert by[2]["video_id"] == "browser-vid" and by[3]["video_id"] == "job-vid"
    assert (
        by[3]["gif_relpath"] == "media/clip_3.gif" and by[3]["raw_clip_relpath"] == "raw/clip_3.mp4"
    )
    assert (ws / "media" / "clip_3.gif").read_bytes() == b"ours-gif"
    assert (ws / "raw" / "clip_3.mp4").exists() and not (ws / "media" / "clip_2.gif").exists()
    assert merged["next_clip_id"] == 4


# ---------------------------------------------------------------- 8
def test_shows_json_valid():
    shows = load_shows(REPO / "site" / "shows.json")
    assert len(shows) == 12
    for s in shows:
        assert s.name and len(s.search_queries) == 2 and s.default_tags
        assert all(t == t.lower() for t in s.default_tags)


# ---------------------------------------------------------------- stage 2
def test_static_site_and_workflows_valid():
    import yaml

    wf_dir = REPO / ".github" / "workflows"
    names = ["deploy-pages", "hunt", "render", "publish"]
    docs = {}
    for n in names:
        path = wf_dir / f"{n}.yml"
        assert path.exists(), path
        docs[n] = yaml.safe_load(path.read_text(encoding="utf-8"))
        triggers = docs[n].get("on") or docs[n].get(True)
        assert "workflow_dispatch" in triggers
    assert "push" in (docs["deploy-pages"].get("on") or docs["deploy-pages"].get(True))
    assert docs["deploy-pages"]["concurrency"] == {"group": "pages", "cancel-in-progress": False}
    assert docs["deploy-pages"]["permissions"] == {
        "contents": "read",
        "pages": "write",
        "id-token": "write",
    }

    expected_inputs = {
        "hunt": {
            "mode",
            "show_name",
            "query",
            "youtube_url",
            "default_tags",
            "limit",
            "triggered_by",
        },
        "render": {
            "mode",
            "limit",
            "retry_failed",
            "clip_id",
            "local_start_sec",
            "local_end_sec",
            "caption_text",
            "triggered_by",
        },
        "publish": {"mode", "triggered_by"},
    }
    for n, inputs in expected_inputs.items():
        d = docs[n]
        trig = d.get("on") or d.get(True)
        assert set(trig["workflow_dispatch"]["inputs"]) == inputs
        assert d["concurrency"] == {"group": "data-branch-write", "cancel-in-progress": False}
        assert d["permissions"] == {"contents": "write"}
        text = (wf_dir / f"{n}.yml").read_text(encoding="utf-8")
        assert "git pull --rebase" not in text and "--force" not in text and "push -f" not in text
        assert (
            "rrw merge-state" in text and "state_base.json" in text and "state_theirs.json" in text
        )
        assert (
            "for attempt in 1 2 3 4 5" in text and "git clone --single-branch --branch data" in text
        )
        assert "git -C workspace push origin HEAD:data" in text
    assert "ffmpeg fonts-dejavu-core" in (wf_dir / "render.yml").read_text(encoding="utf-8")

    for f in ("index.html", "styles.css", "zip.js", "app.js"):
        p = REPO / "site" / f
        assert p.exists() and p.stat().st_size > 0, f
    app_js = (REPO / "site" / "app.js").read_text(encoding="utf-8")
    assert "application/vnd.github.raw+json" in app_js
    assert "TextDecoder" in app_js and "buildStoreZip" in app_js


def test_pages_paths_and_workflow_hardening():
    import re

    import yaml

    html = (REPO / "site" / "index.html").read_text(encoding="utf-8")
    for ref in ("./styles.css", "./zip.js", "./app.js"):
        assert ref in html, ref
    assert not re.search(r'(?:src|href)="/(?!/)', html)
    app_js = (REPO / "site" / "app.js").read_text(encoding="utf-8")
    assert 'fetch("./shows.json"' in app_js
    assert not re.search(r'fetch\(\s*["\']/(?!/)', app_js)
    css = (REPO / "site" / "styles.css").read_text(encoding="utf-8")
    assert not re.search(r"url\(\s*['\"]?/(?!/)", css)
    # sign-out clears only our own keys
    assert (
        "localStorage.clear" not in app_js
        and "removeItem(LS_TOKEN)" in app_js
        and "removeItem(LS_REPO)" in app_js
    )

    wf_dir = REPO / ".github" / "workflows"
    deploy = yaml.safe_load((wf_dir / "deploy-pages.yml").read_text(encoding="utf-8"))
    job = deploy["jobs"]["deploy"]
    assert job["environment"] == {
        "name": "github-pages",
        "url": "${{ steps.deployment.outputs.page_url }}",
    }
    for n in ("hunt", "render", "publish"):
        d = yaml.safe_load((wf_dir / f"{n}.yml").read_text(encoding="utf-8"))
        steps = d["jobs"][n]["steps"]
        for s in steps:
            assert "${{" not in s.get("run", ""), f"{n}: expression inside run: {s.get('name')}"
        text = (wf_dir / f"{n}.yml").read_text(encoding="utf-8")
        assert "git init -q -b data" in text and '"clips": []' in text
        assert "git -C workspace diff --cached --quiet" in text and "exit 0" in text


def test_token_persists_unless_401():
    js = (REPO / "site" / "app.js").read_text(encoding="utf-8")
    assert "localStorage.setItem(LS_TOKEN" in js
    assert "e.status === 401) { signOut" in js
    assert "e.status === 403 || e.status === 404) { signOut" not in js


def test_google_gateway_and_no_embedded_tokens():
    import re
    import shutil

    cfg = json.loads((REPO / "site" / "config.json").read_text(encoding="utf-8"))
    assert set(cfg) == {"apiBase", "repo"}
    js = (REPO / "site" / "app.js").read_text(encoding="utf-8")
    assert (
        'S.mode === "proxy"' in js
        and "/auth/login" in js
        and "localStorage.removeItem(LS_SESSION)" in js
    )
    worker_src = (REPO / "worker" / "src" / "index.js").read_text(encoding="utf-8")
    emails = re.search(r"ALLOWED_EMAILS = \[(.*?)\]", worker_src, re.DOTALL).group(1)
    assert sorted(re.findall(r'"([^"]+)"', emails)) == [
        "alistair.johnston@gmail.com",
        "martin.davies@gmail.com",
    ]
    assert "requireSession" in worker_src and "GITHUB_TOKEN" in worker_src
    token_re = re.compile(r"(github_pat_|ghp_)[A-Za-z0-9_]{20,}")
    for folder in ("site", "worker/src", ".github"):
        for path in (REPO / folder).rglob("*"):
            if path.is_file():
                assert not token_re.search(path.read_text(encoding="utf-8", errors="ignore")), path

    node = shutil.which("node")
    if node:
        proc = subprocess.run(
            [node, "--test", "worker/test/worker.test.mjs"],
            check=False,
            cwd=REPO,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, proc.stdout[-2000:] + proc.stderr[-2000:]
