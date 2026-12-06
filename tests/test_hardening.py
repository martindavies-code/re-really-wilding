import pytest

from rrw.config import Settings
from rrw.retry import is_permanent_client_error, retry_with_backoff


class _E(Exception):
    def __init__(self, code):
        super().__init__(f"http {code}")
        self.code = code


def test_permanent_4xx_not_retried():
    calls = []

    def fn():
        calls.append(1)
        raise _E(400)

    with pytest.raises(_E):
        retry_with_backoff(fn, max_attempts=3, base_delay=0.01)
    assert len(calls) == 1


def test_429_and_5xx_still_retried():
    assert not is_permanent_client_error(_E(429))
    assert not is_permanent_client_error(_E(503))
    assert is_permanent_client_error(_E(403))
    calls = []

    def fn():
        calls.append(1)
        if len(calls) < 3:
            raise _E(429)
        return "ok"

    assert retry_with_backoff(fn, max_attempts=3, base_delay=0.01) == "ok"


def test_redact_removes_keys():
    s = Settings(gemini_api_key="AIzaSECRETKEY123", youtube_api_key="short")
    assert "AIzaSECRETKEY123" not in s.redact("boom ?key=AIzaSECRETKEY123 end")
    assert s.redact("short stays") == "short stays"  # too short to treat as a secret


def test_caption_with_percent_renders(tmp_path):
    import shutil
    import subprocess

    if not shutil.which("ffmpeg"):
        pytest.skip("ffmpeg missing")
    from rrw.gif_maker import render_gif

    src = tmp_path / "s.mp4"
    subprocess.run(
        [
            "ffmpeg",
            "-loglevel",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            "testsrc=size=320x240:rate=10",
            "-t",
            "2",
            "-pix_fmt",
            "yuv420p",
            str(src),
        ],
        check=True,
    )
    plain, _ = render_gif(src, tmp_path / "a.gif", 0, 1.5, "")
    pct, _ = render_gif(src, tmp_path / "b.gif", 0, 1.5, "100% %{localtime} wrong")
    assert plain.read_bytes() != pct.read_bytes()  # text actually drawn, not dropped or expanded


def test_fallback_windows_are_marked():
    from rrw.discover import propose_candidate_windows
    from rrw.store import VideoRecord

    v = VideoRecord(
        video_id="x" * 11, show_name="S", title="t", url="u", duration_sec=300, created_at="now"
    )
    w = propose_candidate_windows(v, None, Settings())
    assert w and all(x["rationale"].startswith("FALLBACK") for x in w)


def test_youtube_bot_block_not_retried():
    calls = []

    def fn():
        calls.append(1)
        raise RuntimeError(
            "yt-dlp failed (exit 1): ERROR: [youtube] x: Sign in to confirm you\u2019re not a bot."
        )

    try:
        retry_with_backoff(
            fn, max_attempts=3, base_delay=0.01, retryable_exceptions=(RuntimeError,)
        )
    except RuntimeError:
        pass
    assert len(calls) == 1
