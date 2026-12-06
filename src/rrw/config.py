"""Configuration, settings, path confinement, and tag helpers."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Iterable
from pathlib import Path
from typing import TYPE_CHECKING

from dotenv import load_dotenv
from pydantic import BaseModel
from pydantic import ValidationError as PydanticValidationError

from .errors import ConfigError, ValidationError

if TYPE_CHECKING:
    from google.genai import types

load_dotenv()

_URL_KEY_RE = re.compile(r"([?&](?:api_)?key=)[^&\s\"']+", re.IGNORECASE)


def resolve_within(base_dir: Path, relpath: str) -> Path:
    """Resolve ``relpath`` inside ``base_dir`` and reject traversal or absolute paths."""
    if not relpath or "\x00" in relpath:
        raise ValidationError(f"Invalid relative path: {relpath!r}")
    candidate = Path(relpath)
    if candidate.is_absolute() or candidate.drive:
        raise ValidationError(f"Absolute path not permitted: {relpath!r}")
    root = Path(base_dir).resolve()
    resolved = (root / candidate).resolve()
    if not resolved.is_relative_to(root):
        raise ValidationError(f"Path escapes workspace: {relpath!r}")
    return resolved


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
        """Remove configured secrets and query-string keys before logging or storing."""
        out = text
        for secret in (
            self.youtube_api_key,
            self.gemini_api_key,
            self.giphy_api_key,
            self.youtube_cookies_b64,
        ):
            if secret and len(secret) >= 8:
                out = out.replace(secret, "***")
        return _URL_KEY_RE.sub(r"\1***", out)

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
    def from_env(cls, workspace_dir: Path | None = None) -> Settings:
        env = os.environ
        try:
            delay = float(env.get("REQUEST_DELAY_SEC") or 1.0)
        except ValueError as exc:
            raise ConfigError(
                f"Invalid REQUEST_DELAY_SEC: {env.get('REQUEST_DELAY_SEC')!r}"
            ) from exc
        if delay < 0:
            raise ConfigError("REQUEST_DELAY_SEC must be >= 0")

        try:
            max_bytes = int(env.get("MAX_GIF_BYTES") or 8_388_608)
        except ValueError as exc:
            raise ConfigError(f"Invalid MAX_GIF_BYTES: {env.get('MAX_GIF_BYTES')!r}") from exc
        if max_bytes < 1024:
            raise ConfigError("MAX_GIF_BYTES must be >= 1024")

        return cls(
            youtube_api_key=env.get("YOUTUBE_API_KEY", ""),
            gemini_api_key=env.get("GEMINI_API_KEY", ""),
            gemini_model=env.get("GEMINI_MODEL") or "gemini-4-hydrogen",
            gemini_thinking_level=env.get("GEMINI_THINKING_LEVEL") or "medium",
            giphy_api_key=env.get("GIPHY_API_KEY", ""),
            giphy_username=env.get("GIPHY_USERNAME", ""),
            youtube_cookies_b64=env.get("YOUTUBE_COOKIES_B64", ""),
            request_delay_sec=delay,
            max_gif_bytes=max_bytes,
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
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        if not isinstance(data, list):
            raise ConfigError(f"Shows config {path} must be a JSON array")
        return [ShowConfig(**item) for item in data]
    except ConfigError:
        raise
    except (OSError, ValueError, TypeError, PydanticValidationError) as exc:
        raise ConfigError(f"Could not load shows config {path}: {exc}") from exc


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


def build_thinking_config(level: str) -> types.ThinkingConfig:
    """Return a google-genai ThinkingConfig for ``level`` (never 'minimal')."""
    from google.genai import types

    lv = (level or "medium").strip().lower()
    if lv not in VALID_THINKING_LEVELS:
        allowed = ", ".join(VALID_THINKING_LEVELS)
        raise ValidationError(
            f"Invalid GEMINI_THINKING_LEVEL {level!r}; use one of {allowed} "
            "('minimal' is rejected by gemini-4-hydrogen)"
        )
    return types.ThinkingConfig(thinking_level=types.ThinkingLevel(lv.upper()))
