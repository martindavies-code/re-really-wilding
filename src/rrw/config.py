"""Configuration, settings and tag helpers."""
from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel

load_dotenv()


class Settings(BaseModel):
    youtube_api_key: str = ""
    gemini_api_key: str = ""
    gemini_model: str = "gemini-4-hydrogen"
    gemini_thinking_level: str = "medium"
    giphy_api_key: str = ""
    giphy_username: str = ""
    youtube_cookies_b64: str = ""
    request_delay_sec: float = 1.0
    max_gif_bytes: int = 8_388_608
    workspace_dir: Path = Path("workspace")
    shows_config_path: Path = Path("site/shows.json")

    def redact(self, text: str) -> str:
        """Remove any configured API key from text before it is logged or stored in state.json."""
        for secret in (self.youtube_api_key, self.gemini_api_key, self.giphy_api_key):
            if secret and len(secret) >= 8:
                text = text.replace(secret, "***")
        return text

    @property
    def state_path(self) -> Path:
        return self.workspace_dir / "state.json"

    @property
    def raw_dir(self) -> Path:
        return self.workspace_dir / "raw"

    @property
    def media_dir(self) -> Path:
        return self.workspace_dir / "media"

    @property
    def exports_dir(self) -> Path:
        return self.workspace_dir / "exports"

    @classmethod
    def from_env(cls, workspace_dir: Path | None = None) -> "Settings":
        env = os.environ
        return cls(
            youtube_api_key=env.get("YOUTUBE_API_KEY", ""),
            gemini_api_key=env.get("GEMINI_API_KEY", ""),
            gemini_model=env.get("GEMINI_MODEL") or "gemini-4-hydrogen",
            gemini_thinking_level=env.get("GEMINI_THINKING_LEVEL") or "medium",
            giphy_api_key=env.get("GIPHY_API_KEY", ""),
            giphy_username=env.get("GIPHY_USERNAME", ""),
            youtube_cookies_b64=env.get("YOUTUBE_COOKIES_B64", ""),
            request_delay_sec=float(env.get("REQUEST_DELAY_SEC") or 1.0),
            max_gif_bytes=int(env.get("MAX_GIF_BYTES") or 8_388_608),
            workspace_dir=workspace_dir or Path(env.get("WORKSPACE_DIR") or "workspace"),
        )


def ensure_workspace(settings: Settings) -> None:
    for d in (settings.workspace_dir, settings.raw_dir, settings.media_dir, settings.exports_dir):
        d.mkdir(parents=True, exist_ok=True)


class ShowConfig(BaseModel):
    name: str
    search_queries: list[str]
    default_tags: list[str]


def load_shows(path: Path) -> list[ShowConfig]:
    import json

    data = json.loads(Path(path).read_text(encoding="utf-8"))
    return [ShowConfig(**item) for item in data]


def normalize_tags(raw_tags: Iterable[str]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for tag in raw_tags:
        t = re.sub(r"\s+", " ", str(tag).strip().lstrip("#").strip()).lower()
        if t and t not in seen:
            seen.add(t)
            out.append(t)
    return out


def parse_tag_csv(text: str) -> list[str]:
    return normalize_tags((text or "").split(","))


VALID_THINKING_LEVELS = ("low", "medium", "high", "xhigh")


def build_thinking_config(level: str):
    """Return a google-genai ThinkingConfig for ``level`` (never 'minimal')."""
    from google.genai import types

    lv = (level or "medium").strip().lower()
    if lv not in VALID_THINKING_LEVELS:
        raise ValueError(
            f"Invalid GEMINI_THINKING_LEVEL {level!r}; use one of {', '.join(VALID_THINKING_LEVELS)} "
            "('minimal' is rejected by gemini-4-hydrogen)"
        )
    return types.ThinkingConfig(thinking_level=types.ThinkingLevel(lv.upper()))
