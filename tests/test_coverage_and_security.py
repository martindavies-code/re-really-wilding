from __future__ import annotations

import base64
import csv
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner
from youtube_transcript_api import YouTubeTranscriptApi, YouTubeTranscriptApiException

from rrw import cli, config, discover, extractor, gif_maker, process, publisher
from rrw.config import Settings, ShowConfig, build_thinking_config, ensure_workspace, load_shows
from rrw.errors import (
    ClipNotFoundError,
    ConfigError,
    GeminiError,
    GiphyError,
    GiphyRateLimitError,
    MediaMissingError,
    MediaToolError,
    StateCorruptError,
    ValidationError,
    YouTubeError,
)
from rrw.retry import is_permanent_client_error, is_transient_http_status, retry_with_backoff
from rrw.store import StateDocument, StateStore, VideoRecord, merge_states, write_json_atomic

NOW = "2026-01-01T00:00:00Z"


def test_config_env_shows_redaction_and_resolve_within(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("YOUTUBE_API_KEY", "yt_secret_123456")
    monkeypatch.setenv("GEMINI_API_KEY", "gm_secret_123456")
    monkeypatch.setenv("GIPHY_API_KEY", "gp_secret_123456")
    monkeypatch.setenv("YOUTUBE_COOKIES_B64", "Y29va2llX3NlY3JldF8xMjM=")
    monkeypatch.setenv("REQUEST_DELAY_SEC", "0.25")
    monkeypatch.setenv("MAX_GIF_BYTES", "2048")
    settings = Settings.from_env(workspace_dir=tmp_path)
    ensure_workspace(settings)
    assert settings.raw_dir.is_dir()
    assert settings.media_dir.is_dir()
    assert settings.exports_dir.is_dir()
    assert settings.request_delay_sec == 0.25
    assert settings.max_gif_bytes == 2048

    redacted = settings.redact(
        "err yt_secret_123456 gm_secret_123456 gp_secret_123456 "
        "Y29va2llX3NlY3JldF8xMjM= https://x.test/?api_key=UNLISTEDSECRET&key=OTHER"
    )
    assert "yt_secret_123456" not in redacted
    assert "gm_secret_123456" not in redacted
    assert "gp_secret_123456" not in redacted
    assert "Y29va2llX3NlY3JldF8xMjM=" not in redacted
    assert "UNLISTEDSECRET" not in redacted
    assert "OTHER" not in redacted

    for bad_env in (
        {"REQUEST_DELAY_SEC": "abc"},
        {"REQUEST_DELAY_SEC": "-1"},
        {"MAX_GIF_BYTES": "nope"},
        {"MAX_GIF_BYTES": "100"},
    ):
        for k, v in bad_env.items():
            monkeypatch.setenv(k, v)
        with pytest.raises(ConfigError):
            Settings.from_env()
        monkeypatch.setenv("REQUEST_DELAY_SEC", "0.25")
        monkeypatch.setenv("MAX_GIF_BYTES", "2048")

    with pytest.raises(ConfigError):
        load_shows(tmp_path / "missing.json")
    bad_shows = tmp_path / "bad.json"
    bad_shows.write_text('{"not": "a list"}', encoding="utf-8")
    with pytest.raises(ConfigError):
        load_shows(bad_shows)

    assert (
        config.resolve_within(tmp_path, "raw/clip_1.mp4") == (tmp_path / "raw/clip_1.mp4").resolve()
    )
    for bad_path in ("", "a\x00b", "../escape.mp4", str(tmp_path / "abs.mp4")):
        with pytest.raises(ValidationError):
            config.resolve_within(tmp_path, bad_path)

    tc = build_thinking_config("high")
    assert tc.thinking_level is not None
    with pytest.raises(ValidationError):
        build_thinking_config("minimal")


def test_process_and_retry_edges(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("shutil.which", lambda _name: None)
    with pytest.raises(MediaToolError):
        process.resolve_executable("missing_tool")

    def boom_timeout(*_a: Any, **_kw: Any) -> Any:
        raise subprocess.TimeoutExpired(cmd=["x"], timeout=1)

    monkeypatch.setattr("subprocess.run", boom_timeout)
    with pytest.raises(MediaToolError, match="timed out"):
        process.run_command(["x"], timeout_sec=1.0, label="tool")

    def boom_os(*_a: Any, **_kw: Any) -> Any:
        raise OSError("missing binary")

    monkeypatch.setattr("subprocess.run", boom_os)
    with pytest.raises(MediaToolError, match="Could not launch"):
        process.run_command(["x"], timeout_sec=1.0, label="tool")

    assert is_transient_http_status(429) and not is_transient_http_status(404)
    assert is_permanent_client_error(YouTubeError("perm", permanent=True))
    assert is_permanent_client_error(SimpleNamespace(status_code=404))  # type: ignore[arg-type]
    assert is_permanent_client_error(SimpleNamespace(resp=SimpleNamespace(status="403")))  # type: ignore[arg-type]
    assert not is_permanent_client_error(SimpleNamespace(code=True))  # type: ignore[arg-type]
    assert not is_permanent_client_error(SimpleNamespace(code="not-int"))  # type: ignore[arg-type]

    seen_logs: list[str] = []

    def always_fail() -> str:
        raise RuntimeError("boom SECRET_KEY_1234")

    with pytest.raises(RuntimeError):
        retry_with_backoff(
            always_fail,
            max_attempts=3,
            base_delay=0.01,
            max_total_delay=0.001,
            redact=lambda s: s.replace("SECRET_KEY_1234", "***"),
        )
    assert not seen_logs

    calls = 0

    def fail_twice() -> str:
        nonlocal calls
        calls += 1
        raise RuntimeError("still failing")

    with pytest.raises(RuntimeError):
        retry_with_backoff(fail_twice, max_attempts=2, base_delay=0.001)
    assert calls == 2


def test_store_edges_and_atomic_write(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    bad_state = tmp_path / "corrupt.json"
    bad_state.write_text("{not-json", encoding="utf-8")
    with pytest.raises(StateCorruptError):
        StateStore(bad_state).load()

    store = StateStore(tmp_path / "state.json")
    assert store.get_clip(999) is None
    assert store.list_clips(status="approved") == []
    assert store.reset_failed_clips() == 0

    with pytest.raises(ClipNotFoundError):
        store.update_clip_rendered(
            1,
            raw_clip_relpath="raw/clip_1.mp4",
            raw_duration_sec=1.0,
            local_start_sec=0.0,
            local_end_sec=1.0,
            gif_relpath="media/clip_1.gif",
            file_size_bytes=1,
            loop_quality_score=5,
            description="d",
            reaction_tags=[],
            show_tags=[],
            caption_text="",
        )
    with pytest.raises(ClipNotFoundError):
        store.update_clip_rerendered(
            1,
            local_start_sec=0.0,
            local_end_sec=1.0,
            gif_relpath="media/clip_1.gif",
            file_size_bytes=1,
            caption_text="",
        )
    with pytest.raises(ClipNotFoundError):
        store.update_clip_status(1, status="approved")

    store.upsert_video("v1", "Show", "Title", "https://youtube.com/watch?v=v1")
    store.upsert_video("v1", "Show2", "Title2", "https://youtube.com/watch?v=v1")
    c = store.insert_candidate_clip("v1", "Show2", raw_clip_relpath="raw/clip_1.mp4")
    store.update_clip_status(c.id, status="approved")
    # cleanup when file on disk is already absent still clears raw_clip_relpath
    assert store.cleanup_processed_raw_files(tmp_path) == []
    assert store.get_clip(c.id).raw_clip_relpath == ""
    # cleanup when already cleared does not rewrite
    assert store.cleanup_processed_raw_files(tmp_path) == []

    # update_clip_rerendered without reviewed_by, and update_clip_status with reviewed_by
    store.update_clip_rerendered(
        c.id,
        local_start_sec=0.0,
        local_end_sec=1.0,
        gif_relpath="media/clip_1.gif",
        file_size_bytes=10,
        caption_text="",
    )
    updated = store.update_clip_status(c.id, status="approved", reviewed_by="martin")
    assert updated.reviewed_by == "martin" and updated.reviewed_at

    # merge_states branches: equal clips, base==theirs, video merges, missing gif/raw on disk
    base_doc = {
        "schema_version": 1,
        "next_clip_id": 2,
        "videos": {
            "v1": {"video_id": "v1", "title": "base"},
            "v2": {"video_id": "v2", "title": "same"},
        },
        "clips": [{"id": 1, "video_id": "v1", "status": "candidate", "updated_at": "1"}],
    }
    ours_doc = {
        "schema_version": 1,
        "next_clip_id": 3,
        "videos": {
            "v1": {"video_id": "v1", "title": "ours"},
            "v2": {"video_id": "v2", "title": "same"},
            "v3": {"video_id": "v3", "title": "only_ours"},
        },
        "clips": [
            {"id": 1, "video_id": "v1", "status": "pending_review", "updated_at": "2"},
            {
                "id": 2,
                "video_id": "v1",
                "source_type": "youtube",
                "source_start_sec": 1,
                "source_end_sec": 5,
                "gif_relpath": "",
                "raw_clip_relpath": "raw/clip_2.mp4",
            },
        ],
    }
    theirs_doc = {
        "schema_version": 1,
        "next_clip_id": 3,
        "videos": {
            "v1": {"video_id": "v1", "title": "theirs"},
            "v2": {"video_id": "v2", "title": "same"},
            "v4": {"video_id": "v4", "title": "only_theirs"},
        },
        "clips": [
            {"id": 1, "video_id": "v1", "status": "candidate", "updated_at": "1"},
            {
                "id": 2,
                "video_id": "v1",
                "source_type": "youtube",
                "source_start_sec": 9,
                "source_end_sec": 12,
            },
        ],
    }
    merged, mapping = merge_states(base_doc, ours_doc, theirs_doc, workspace_dir=tmp_path)
    assert mapping == {2: 3}
    assert set(merged["videos"]) == {"v1", "v2", "v3", "v4"}
    assert merged["videos"]["v1"]["title"] == "ours"

    # write_json_atomic cleans temp file on failure
    monkeypatch.setattr("os.replace", lambda *_a: (_ for _ in ()).throw(OSError("disk full")))
    with pytest.raises(OSError):
        write_json_atomic(tmp_path / "fail.json", {"ok": True})
    assert not list(tmp_path.glob(".fail.json.*.tmp"))


def test_gif_maker_error_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(gif_maker, "resolve_executable", lambda name: name)
    monkeypatch.setattr(
        gif_maker,
        "run_command",
        lambda *_a, **_kw: subprocess.CompletedProcess([], 1, "", "bad file"),
    )
    with pytest.raises(MediaToolError, match="ffprobe failed"):
        gif_maker.probe_duration(tmp_path / "x.mp4")

    monkeypatch.setattr(
        gif_maker,
        "run_command",
        lambda *_a, **_kw: subprocess.CompletedProcess([], 0, "N/A\n", ""),
    )
    with pytest.raises(MediaToolError, match="Could not parse"):
        gif_maker.probe_duration(tmp_path / "x.mp4")

    monkeypatch.setattr(gif_maker, "_FONT_CANDIDATES", [tmp_path / "missing.ttf"])
    assert gif_maker.find_system_font() is None

    monkeypatch.setattr(
        gif_maker,
        "run_command",
        lambda *_a, **_kw: subprocess.CompletedProcess([], 1, "", "encode fail"),
    )
    with pytest.raises(MediaToolError, match="ffmpeg failed"):
        gif_maker.render_gif(tmp_path / "x.mp4", tmp_path / "out.gif", 0.0, 1.0)
    assert not (tmp_path / "out.tmp.gif").exists()


def test_extractor_cookies_download_and_gemini(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with extractor.optional_cookies_file("") as p:
        assert p is None
    with pytest.raises(ConfigError):
        with extractor.optional_cookies_file("not-base64!!!"):
            pass
    good_b64 = base64.b64encode(b"# Netscape HTTP Cookie File\n").decode("ascii")
    with extractor.optional_cookies_file(good_b64) as p:
        assert p is not None and p.exists()
    assert not p.exists()

    with pytest.raises(ValidationError):
        extractor.download_segment("file:///etc/passwd", 0, 5, tmp_path / "a.mp4")

    def fake_ok_dl(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        out_idx = cmd.index("-o") + 1
        Path(cmd[out_idx]).write_bytes(b"mp4")
        return subprocess.CompletedProcess(cmd, 0, "", "")

    monkeypatch.setattr(extractor, "run_command", fake_ok_dl)
    dl_path = extractor.download_segment(
        "https://www.youtube.com/watch?v=abcdefghijk",
        1.0,
        5.0,
        tmp_path / "dl.mp4",
        cookies_b64=good_b64,
    )
    assert dl_path.exists()

    # yt-dlp reports 0 without creating file
    monkeypatch.setattr(
        extractor,
        "run_command",
        lambda cmd, **_kw: subprocess.CompletedProcess(cmd, 0, "", ""),
    )
    monkeypatch.setattr("rrw.retry.time.sleep", lambda _s: None)
    with pytest.raises(YouTubeError, match="was not created"):
        extractor.download_segment(
            "https://www.youtube.com/watch?v=abcdefghijk", 1.0, 5.0, tmp_path / "missing.mp4"
        )

    # yt-dlp returns non-zero with bot-check -> no retry
    calls = 0

    def bot_fail(cmd: list[str], **_kw: Any) -> subprocess.CompletedProcess[str]:
        nonlocal calls
        calls += 1
        return subprocess.CompletedProcess(cmd, 1, "", "Sign in to confirm you're not a bot")

    monkeypatch.setattr(extractor, "run_command", bot_fail)
    with pytest.raises(YouTubeError):
        extractor.download_segment(
            "https://www.youtube.com/watch?v=abcdefghijk", 1.0, 5.0, tmp_path / "bot.mp4"
        )
    assert calls == 1

    assert extractor.clamp_clip_bounds(1.0, 2.0, 0.0) == (0.0, 0.0)
    assert extractor.clamp_clip_bounds(4.0, 1.0, 10.0) == (1.0, 4.0)

    # Gemini missing API key
    seg = tmp_path / "seg.mp4"
    seg.write_bytes(b"0000")
    with pytest.raises(ConfigError):
        extractor.analyse_segment_with_gemini(seg, "Show", 5.0, [], Settings(gemini_api_key=""))

    # Gemini inline + JSON text fallback + empty text error + large file upload polling/delete
    class FakeFiles:
        def __init__(
            self, state_seq: list[str], uri: str = "gs://x", name: str = "files/1"
        ) -> None:
            self.seq = list(state_seq)
            self.uri = uri
            self.name = name
            self.deleted: list[str] = []

        def upload(self, **_kw: Any) -> Any:
            return SimpleNamespace(
                name=self.name, uri=self.uri, state=SimpleNamespace(name=self.seq.pop(0))
            )

        def get(self, **_kw: Any) -> Any:
            return SimpleNamespace(
                name=self.name, uri=self.uri, state=SimpleNamespace(name=self.seq.pop(0))
            )

        def delete(self, name: str) -> None:
            self.deleted.append(name)
            raise RuntimeError("cleanup warning")

    class FakeModels:
        def __init__(self, text: str | None) -> None:
            self.text = text

        def generate_content(self, **_kw: Any) -> Any:
            return SimpleNamespace(parsed=None, text=self.text)

    class FakeClient:
        def __init__(self, files: Any, text: str | None) -> None:
            self.files = files
            self.models = FakeModels(text)

    valid_json = json.dumps(
        {
            "local_start_sec": 0.5,
            "local_end_sec": 2.5,
            "loop_quality_score": 15,
            "description": "funny",
            "reaction_tags": ["What"],
            "show_tags": ["BBC"],
            "suggested_caption": " hi ",
        }
    )
    import google.genai as genai

    monkeypatch.setattr(genai, "Client", lambda api_key: FakeClient(FakeFiles([]), valid_json))
    res = extractor.analyse_segment_with_gemini(seg, "Show", 5.0, [], Settings(gemini_api_key="k"))
    assert res.loop_quality_score == 10 and res.suggested_caption == "hi"

    monkeypatch.setattr(genai, "Client", lambda api_key: FakeClient(FakeFiles([]), None))
    with pytest.raises(GeminiError, match="empty analysis"):
        extractor.analyse_segment_with_gemini(seg, "Show", 5.0, [], Settings(gemini_api_key="k"))

    # Force file upload path by lowering INLINE_LIMIT_BYTES
    monkeypatch.setattr(extractor, "INLINE_LIMIT_BYTES", 1)
    monkeypatch.setattr(extractor.time, "sleep", lambda _s: None)
    ff = FakeFiles(["PROCESSING", "ACTIVE"])
    monkeypatch.setattr(genai, "Client", lambda api_key: FakeClient(ff, valid_json))
    res2 = extractor.analyse_segment_with_gemini(seg, "Show", 5.0, [], Settings(gemini_api_key="k"))
    assert res2.reaction_tags == ["what"] and ff.deleted == ["files/1"]

    monkeypatch.setattr(
        genai, "Client", lambda api_key: FakeClient(FakeFiles(["FAILED"]), valid_json)
    )
    with pytest.raises(GeminiError, match="processing failed"):
        extractor.analyse_segment_with_gemini(seg, "Show", 5.0, [], Settings(gemini_api_key="k"))

    # candidate batch path + missing shows.json + delay + missing video + rerender errors
    settings = Settings(
        workspace_dir=tmp_path / "ws",
        request_delay_sec=0.01,
        shows_config_path=tmp_path / "no_shows.json",
    )
    store = StateStore(settings.state_path)
    store.upsert_video("v1", "S", "T", "https://www.youtube.com/watch?v=abcdefghijk")
    c1 = store.insert_candidate_clip("v1", "S", 1, 5)
    c2 = store.insert_candidate_clip("missing_v", "S", 1, 5)
    c3 = store.insert_candidate_clip(
        "v1", "S", source_type="upload", raw_clip_relpath="", status="uploaded_pending_ai"
    )

    def fake_dl(_u: str, _s: float, _e: float, out: Path, _c: str) -> Path:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"x")
        return Path(out)

    def fake_render(_i: Path, out: Path, *_a: Any) -> tuple[Path, int]:
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_bytes(b"GIF89a")
        return Path(out), 6

    monkeypatch.setattr(extractor, "download_segment", fake_dl)
    monkeypatch.setattr(extractor, "probe_duration", lambda _p: 5.0)
    monkeypatch.setattr(
        extractor,
        "analyse_segment_with_gemini",
        lambda *_a: extractor.ClipAnalysis(
            local_start_sec=0.0,
            local_end_sec=2.0,
            loop_quality_score=8,
            description="ok",
        ),
    )
    monkeypatch.setattr(extractor, "render_gif", fake_render)
    batch = extractor.render_batch(store, settings, limit=5)
    assert batch["rendered"] == [c1.id] and set(batch["failed"]) == {c2.id, c3.id}

    with pytest.raises(ClipNotFoundError):
        extractor.rerender_single_clip(store, settings, 999, 0.0, 1.0, "")
    with pytest.raises(MediaMissingError):
        extractor.rerender_single_clip(store, settings, c3.id, 0.0, 1.0, "")
    # missing raw file on disk for c1 after deleting it
    (settings.workspace_dir / "raw" / "clip_1.mp4").unlink()
    with pytest.raises(MediaMissingError):
        extractor.rerender_single_clip(store, settings, c1.id, 0.0, 1.0, "")


def test_discover_windows_api_and_ytdlp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    with pytest.raises(ValidationError):
        discover.parse_iso8601_duration("BAD")
    assert discover.generate_fallback_windows(0) == []
    assert discover.generate_fallback_windows(5) == [
        {"start_sec": 0.5, "end_sec": 5.0, "rationale": "Evenly spaced fallback window"}
    ]

    wins = discover._validate_windows(
        [
            discover.CandidateWindow(start_sec=0, end_sec=3, rationale="too short"),
            discover.CandidateWindow(start_sec=10, end_sec=22, rationale="ok1"),
            discover.CandidateWindow(start_sec=11, end_sec=21, rationale="overlap"),
            discover.CandidateWindow(start_sec=30, end_sec=40, rationale="ok2"),
            discover.CandidateWindow(start_sec=50, end_sec=60, rationale="ok3"),
            discover.CandidateWindow(start_sec=70, end_sec=80, rationale="ok4"),
            discover.CandidateWindow(start_sec=90, end_sec=100, rationale="over cap"),
        ],
        duration_sec=120,
    )
    assert [w["rationale"] for w in wins] == ["ok1", "ok2", "ok3", "ok4"]

    # Gemini proposal success and error fallback
    import google.genai as genai

    video = VideoRecord(
        video_id="abcdefghijk", show_name="S", title="T", url="u", duration_sec=120, created_at=NOW
    )
    transcript = [{"text": "hello", "start": 10.0, "duration": 2.0}]

    class FakeClient:
        def __init__(self, payload: Any) -> None:
            self.models = SimpleNamespace(generate_content=lambda **_kw: payload)

    good_resp = SimpleNamespace(
        parsed=discover.CandidateWindowList(
            candidates=[discover.CandidateWindow(start_sec=10, end_sec=22, rationale="laugh")]
        )
    )
    monkeypatch.setattr(genai, "Client", lambda api_key: FakeClient(good_resp))
    got = discover.propose_candidate_windows(video, transcript, Settings(gemini_api_key="k"))
    assert got == [{"start_sec": 10.0, "end_sec": 22.0, "rationale": "laugh"}]

    monkeypatch.setattr(
        genai, "Client", lambda api_key: FakeClient(SimpleNamespace(parsed=None, text=None))
    )
    fb = discover.propose_candidate_windows(video, transcript, Settings(gemini_api_key="k"))
    assert fb[0]["rationale"].startswith("FALLBACK")

    # _fetch_metadata_ytdlp
    with pytest.raises(ValidationError):
        discover._fetch_metadata_ytdlp("ftp://bad", Settings())
    monkeypatch.setattr(
        discover,
        "run_command",
        lambda *_a, **_kw: subprocess.CompletedProcess(
            [], 0, json.dumps({"title": "Clip", "uploader": "BBC", "duration": 42}), ""
        ),
    )
    meta = discover._fetch_metadata_ytdlp("https://youtu.be/dQw4w9WgXcQ", Settings())
    assert meta == {"title": "Clip", "channel": "BBC", "duration_sec": 42}

    monkeypatch.setattr(
        discover, "run_command", lambda *_a, **_kw: subprocess.CompletedProcess([], 1, "", "err")
    )
    with pytest.raises(YouTubeError):
        discover._fetch_metadata_ytdlp("https://youtu.be/dQw4w9WgXcQ", Settings())

    # ingest_youtube_url with yt-dlp fallback and skipped duplicate, plus API path
    store = StateStore(tmp_path / "state.json")
    monkeypatch.setattr(
        discover,
        "_fetch_metadata_ytdlp",
        lambda _u, _s: {"title": "Clip", "channel": "BBC", "duration_sec": 60},
    )
    monkeypatch.setattr(discover, "fetch_transcript", lambda _vid: None)
    r1 = discover.ingest_youtube_url(
        "https://youtu.be/dQw4w9WgXcQ", "S", store, Settings(), default_tags=["BBC"]
    )
    assert not r1["skipped"] and len(r1["clip_ids"]) == 3
    r2 = discover.ingest_youtube_url("https://youtu.be/dQw4w9WgXcQ", "S", store, Settings())
    assert r2["skipped"]

    # hunt_show & hunt_custom_query with mocked YouTube client
    class FakeReq:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._p = payload

        def execute(self) -> dict[str, Any]:
            return self._p

    class FakeYT:
        def search(self) -> Any:
            return SimpleNamespace(
                list=lambda **_kw: FakeReq(
                    {
                        "items": [
                            {"id": {"videoId": "vid00000001"}},
                            {"id": {"videoId": "vid00000002"}},
                        ]
                    }
                )
            )

        def videos(self) -> Any:
            def _list(**kw: Any) -> FakeReq:
                if kw.get("id") == "notfound001":
                    return FakeReq({"items": []})
                return FakeReq(
                    {
                        "items": [
                            {
                                "id": kw["id"].split(",")[0],
                                "snippet": {"title": "Show Clip", "channelTitle": "CBBC"},
                                "contentDetails": {"duration": "PT45S"},
                            }
                        ]
                    }
                )

            return SimpleNamespace(list=_list)

    with pytest.raises(ConfigError):
        discover.hunt_show(
            ShowConfig(name="S", search_queries=["q"], default_tags=[]), 1, store, Settings()
        )
    with pytest.raises(ValidationError):
        discover.hunt_show(
            ShowConfig(name="S", search_queries=["q"], default_tags=[]),
            0,
            store,
            Settings(youtube_api_key="k"),
        )

    monkeypatch.setattr(discover, "_youtube_client", lambda _s: FakeYT())
    with pytest.raises(YouTubeError):
        discover.ingest_youtube_url(
            "https://youtu.be/notfound001", "S", store, Settings(youtube_api_key="k")
        )
    ok_api = discover.ingest_youtube_url(
        "https://youtu.be/api00000001", "S", store, Settings(youtube_api_key="k")
    )
    assert ok_api["video_id"] == "api00000001"

    res_hunt = discover.hunt_custom_query(
        "S", "q", 1, store, Settings(youtube_api_key="k", request_delay_sec=0)
    )
    assert res_hunt["videos_added"] == ["vid00000001"]

    def raise_yta(*_a: Any, **_k: Any) -> Any:
        raise YouTubeTranscriptApiException("disabled")

    monkeypatch.setattr(YouTubeTranscriptApi, "fetch", raise_yta)
    assert discover.fetch_transcript("abcdefghijk") is None

    class MultiYT(FakeYT):
        def search(self) -> Any:
            return SimpleNamespace(
                list=lambda **_kw: FakeReq(
                    {
                        "items": [
                            {"id": {"videoId": "vid00000001"}},
                            {"id": {"videoId": "vid00000002"}},
                            {"id": {"videoId": "vid00000003"}},
                        ]
                    }
                )
            )

    monkeypatch.setattr(discover, "_youtube_client", lambda _s: MultiYT())
    res_multi = discover.hunt_show(
        ShowConfig(name="S", search_queries=["q1", "q2"], default_tags=["t"]),
        1,
        store,
        Settings(youtube_api_key="k", request_delay_sec=0),
    )
    assert res_multi["videos_added"] == ["vid00000002"]


def test_publisher_live_and_errors(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    settings = Settings(workspace_dir=tmp_path, giphy_api_key="KEY123456", giphy_username="")
    store = StateStore(settings.state_path)
    video = store.upsert_video(
        "abcdefghijk", "S", "T", "https://www.youtube.com/watch?v=abcdefghijk"
    )
    c = store.insert_candidate_clip("abcdefghijk", "S")
    store.update_clip_rendered(
        c.id,
        raw_clip_relpath="raw/clip_1.mp4",
        raw_duration_sec=4.0,
        local_start_sec=0.0,
        local_end_sec=2.0,
        gif_relpath="media/clip_1.gif",
        file_size_bytes=6,
        loop_quality_score=8,
        description="d",
        reaction_tags=["=cmd", "what"],
        show_tags=["bbc"],
        caption_text="c",
    )
    store.update_clip_status(c.id, status="approved")
    clip = store.get_clip(c.id)
    assert clip is not None

    with pytest.raises(MediaMissingError):
        publisher.publish_clip_to_giphy(clip, video, settings, dry_run=False)

    (tmp_path / "media").mkdir(parents=True, exist_ok=True)
    (tmp_path / "media" / "clip_1.gif").write_bytes(b"GIF89a")

    with pytest.raises(ConfigError):
        publisher.publish_clip_to_giphy(
            clip, video, settings.model_copy(update={"giphy_api_key": ""}), dry_run=False
        )

    # 429 rate limit
    c429 = httpx.Client(transport=httpx.MockTransport(lambda _r: httpx.Response(429)))
    with pytest.raises(GiphyRateLimitError):
        publisher.publish_clip_to_giphy(
            clip, video, settings, dry_run=False, client=c429, store=store
        )

    # 503 then 200 retry success
    monkeypatch.setattr("rrw.retry.time.sleep", lambda _s: None)
    attempts = 0

    def handler(_req: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(503)
        return httpx.Response(200, json={"data": {"id": "gip123"}})

    res = publisher.publish_clip_to_giphy(
        clip,
        video,
        settings,
        dry_run=False,
        client=httpx.Client(transport=httpx.MockTransport(handler)),
        store=store,
    )
    assert res["giphy_id"] == "gip123" and store.get_clip(c.id).status == "published"

    # Missing data.id and non-dict payload
    bad_client = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json={"data": {}}))
    )
    with pytest.raises(GiphyError):
        publisher.publish_clip_to_giphy(
            clip, None, settings, dry_run=False, client=bad_client, store=store
        )
    list_client = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, json=[]))
    )
    with pytest.raises(GiphyError, match="unexpected payload"):
        publisher.publish_clip_to_giphy(
            clip, video, settings, dry_run=False, client=list_client, store=store
        )

    # Tenor formula neutralization + skipping missing GIF
    missing_clip = clip.model_copy(update={"id": 99, "gif_relpath": ""})
    pack = publisher.export_tenor_staging([clip, missing_clip], {video.video_id: video}, settings)
    assert pack["count"] == 1
    rows = list(csv.reader((Path(pack["directory"]) / "tags.csv").open(encoding="utf-8")))
    assert rows[1][2].startswith("'=cmd")


def test_cli_all_commands(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    runner = CliRunner()
    monkeypatch.setenv("WORKSPACE_DIR", str(tmp_path))
    monkeypatch.setenv("YOUTUBE_API_KEY", "yt_secret_cli")
    monkeypatch.setenv("GEMINI_API_KEY", "gm_secret_cli")
    monkeypatch.setenv("GIPHY_API_KEY", "gp_secret_cli")

    r = runner.invoke(cli.app, ["status"])
    assert r.exit_code == 0 and '"videos": 0' in r.stdout

    # hunt errors + show/custom/url
    assert runner.invoke(cli.app, ["hunt", "--mode", "show"]).exit_code == 1
    assert runner.invoke(cli.app, ["hunt", "--mode", "show", "--show", "NoSuchShow"]).exit_code == 1
    assert runner.invoke(cli.app, ["hunt", "--mode", "custom"]).exit_code == 1
    assert runner.invoke(cli.app, ["hunt", "--mode", "url"]).exit_code == 1
    assert runner.invoke(cli.app, ["hunt", "--mode", "bogus"]).exit_code == 1

    monkeypatch.setattr(
        discover, "hunt_show", lambda s, _lim, _st, _se, added_by="": {"show": s.name}
    )
    monkeypatch.setattr(discover, "hunt_custom_query", lambda *a, **k: {"custom": True})
    monkeypatch.setattr(discover, "ingest_youtube_url", lambda *a, **k: {"url": True})
    assert (
        runner.invoke(
            cli.app, ["hunt", "--mode", "show", "--show", "ChuckleVision", "--default-tags", "cbbc"]
        ).exit_code
        == 0
    )
    assert runner.invoke(cli.app, ["hunt", "--mode", "custom", "--query", "pat"]).exit_code == 0
    assert (
        runner.invoke(
            cli.app, ["hunt", "--mode", "url", "--url", "https://youtu.be/dQw4w9WgXcQ"]
        ).exit_code
        == 0
    )

    # render & rerender
    monkeypatch.setattr("rrw.gif_maker.check_ffmpeg_available", lambda: None)
    monkeypatch.setattr(
        extractor, "render_batch", lambda *_a, **_k: {"processed": 0, "rendered": [], "failed": []}
    )
    r_render = runner.invoke(cli.app, ["render", "--retry-failed"])
    assert r_render.exit_code == 0 and "Reset 0" in r_render.stdout

    def fail_render(*_a: Any, **_k: Any) -> Any:
        raise MediaToolError("ffmpeg missing")

    monkeypatch.setattr(extractor, "render_batch", fail_render)
    assert runner.invoke(cli.app, ["render"]).exit_code == 1

    monkeypatch.setattr(
        extractor,
        "rerender_single_clip",
        lambda *_a, **_k: SimpleNamespace(id=1, render_version=2, gif_relpath="media/clip_1.gif"),
    )
    assert (
        runner.invoke(
            cli.app, ["rerender", "--clip-id", "1", "--start", "0", "--end", "2"]
        ).exit_code
        == 0
    )

    def fail_rerender(*_a: Any, **_k: Any) -> Any:
        raise ClipNotFoundError("no clip")

    monkeypatch.setattr(extractor, "rerender_single_clip", fail_rerender)
    assert (
        runner.invoke(
            cli.app, ["rerender", "--clip-id", "9", "--start", "0", "--end", "2"]
        ).exit_code
        == 1
    )

    # publish dry-run, live max_uploads, 429, 3 failures, tenor, cleanup
    store = StateStore(tmp_path / "state.json")
    store.upsert_video("abcdefghijk", "S", "T", "https://youtube.com/watch?v=abcdefghijk")
    for _i in range(1, 5):
        c = store.insert_candidate_clip("abcdefghijk", "S")
        store.update_clip_status(c.id, status="approved")

    (tmp_path / "raw").mkdir(parents=True, exist_ok=True)
    (tmp_path / "raw" / "clip_1.mp4").write_bytes(b"mp4")

    monkeypatch.setattr(publisher, "publish_clip_to_giphy", lambda c, *_a, **_k: {"clip_id": c.id})
    assert runner.invoke(cli.app, ["publish", "--dry-run"]).exit_code == 0
    assert (
        runner.invoke(
            cli.app, ["publish", "--live", "--max-uploads", "1", "--export-tenor"]
        ).exit_code
        == 0
    )

    def rate_limit(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise GiphyRateLimitError("429")

    monkeypatch.setattr(publisher, "publish_clip_to_giphy", rate_limit)
    assert "Stopping:" in runner.invoke(cli.app, ["publish", "--live"]).stdout

    def fail_redacted(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise GiphyError("bad gp_secret_cli")

    monkeypatch.setattr(publisher, "publish_clip_to_giphy", fail_redacted)
    r_fail = runner.invoke(cli.app, ["publish", "--live"])
    assert r_fail.exit_code == 1 and "gp_secret_cli" not in r_fail.output

    r_clean = runner.invoke(cli.app, ["cleanup-raw"])
    assert r_clean.exit_code == 0 and "removed raw/clip_1.mp4" in r_clean.stdout

    # merge-state
    b = tmp_path / "b.json"
    o = tmp_path / "o.json"
    t = tmp_path / "t.json"
    out = tmp_path / "out.json"
    b.write_text(json.dumps(StateDocument().model_dump(mode="json")), encoding="utf-8")
    o.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "next_clip_id": 2,
                "videos": {},
                "clips": [{"id": 1, "video_id": "a", "source_start_sec": 0, "source_end_sec": 5}],
            }
        ),
        encoding="utf-8",
    )
    t.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "next_clip_id": 2,
                "videos": {},
                "clips": [{"id": 1, "video_id": "b", "source_start_sec": 0, "source_end_sec": 5}],
            }
        ),
        encoding="utf-8",
    )
    r_merge = runner.invoke(
        cli.app,
        ["merge-state", "--base", str(b), "--ours", str(o), "--theirs", str(t), "--out", str(out)],
    )
    assert r_merge.exit_code == 0 and "renumbered:" in r_merge.stdout
    bad = tmp_path / "bad.json"
    bad.write_text("[]", encoding="utf-8")
    assert (
        runner.invoke(
            cli.app,
            [
                "merge-state",
                "--base",
                str(bad),
                "--ours",
                str(o),
                "--theirs",
                str(t),
                "--out",
                str(out),
            ],
        ).exit_code
        == 1
    )
