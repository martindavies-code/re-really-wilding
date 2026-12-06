"""Domain and external-service exception hierarchy for Re-Really Wilding."""

from __future__ import annotations


class RRWError(Exception):
    """Base exception for all Re-Really Wilding errors."""


class FatalRRWError(RRWError):
    """Non-retryable configuration, validation, state, or local-tool failure."""


class ConfigError(FatalRRWError, RuntimeError):
    """Missing or invalid configuration or credentials."""


class ValidationError(FatalRRWError, ValueError):
    """Invalid user input, URL, path, or clip bounds."""


class ClipNotFoundError(FatalRRWError, KeyError):
    """Requested clip ID does not exist in state."""


class MediaMissingError(FatalRRWError, FileNotFoundError):
    """Expected local media file is missing on disk."""


class MediaToolError(FatalRRWError, RuntimeError):
    """Local media tool (ffmpeg/ffprobe) is missing, timed out, or failed."""


class StateCorruptError(FatalRRWError, RuntimeError):
    """State document could not be read or parsed."""


class ExternalServiceError(RRWError, RuntimeError):
    """Failure returned by an upstream service (YouTube, Gemini, GIPHY)."""


class YouTubeError(ExternalServiceError):
    """YouTube Data API, transcript, or yt-dlp failure."""

    def __init__(self, message: str, *, code: int | None = None, permanent: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.permanent = permanent


class GeminiError(ExternalServiceError):
    """Gemini API or Files API failure."""

    def __init__(self, message: str, *, code: int | None = None, permanent: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.permanent = permanent


class GiphyError(ExternalServiceError):
    """GIPHY API failure."""


class GiphyRateLimitError(GiphyError):
    """HTTP 429 from GIPHY: stop uploading, leave remaining clips approved."""


class GiphyTransientError(GiphyError):
    """Retryable 5xx from GIPHY."""
