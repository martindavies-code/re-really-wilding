"""Retry helpers with jitter, permanent-error detection, and redaction."""

from __future__ import annotations

import logging
import secrets
import time
from collections.abc import Callable
from typing import TypeVar

log = logging.getLogger(__name__)
T = TypeVar("T")

TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
_RNG = secrets.SystemRandom()

PERMANENT_MESSAGE_MARKERS = (
    "sign in to confirm",
    "confirm you're not a bot",
    "confirm you\u2019re not a bot",
    "confirm you're human",
    "confirm you\u2019re human",
)


def is_transient_http_status(status_code: int) -> bool:
    return status_code in TRANSIENT_STATUSES


def is_permanent_client_error(exc: BaseException) -> bool:
    """True for permanent 4xx errors or YouTube bot checks where retrying cannot help."""
    if getattr(exc, "permanent", False) is True:
        return True
    text = str(exc).lower()
    if any(m in text for m in PERMANENT_MESSAGE_MARKERS):
        return True
    raw_code: object = getattr(exc, "code", None)
    if raw_code is None:
        raw_code = getattr(exc, "status_code", None)
    if raw_code is None:
        resp = getattr(exc, "resp", None)
        raw_code = getattr(resp, "status", None)
    if isinstance(raw_code, bool) or not isinstance(raw_code, int | str):
        return False
    try:
        code = int(raw_code)
    except ValueError:
        return False
    return 400 <= code < 500 and code not in (408, 429)


def retry_with_backoff(
    fn: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay: float = 1.5,
    retryable_exceptions: tuple[type[Exception], ...] = (Exception,),
    max_total_delay: float = 30.0,
    redact: Callable[[str], str] | None = None,
) -> T:
    """Execute ``fn`` up to ``max_attempts`` times with exponential backoff and jitter."""
    attempt = 0
    elapsed_delay = 0.0
    while True:
        attempt += 1
        try:
            return fn()
        except retryable_exceptions as exc:
            msg = redact(str(exc)) if redact is not None else str(exc)
            if is_permanent_client_error(exc):
                log.error("Not retrying permanent error: %s", msg)
                raise
            if attempt >= max_attempts:
                log.error("Giving up after %d attempts: %s", attempt, msg)
                raise
            delay = base_delay * (2 ** (attempt - 1)) + _RNG.uniform(0.0, base_delay / 2.0)
            remaining = max_total_delay - elapsed_delay
            if remaining <= 0:
                log.error("Retry delay budget (%.1fs) exhausted: %s", max_total_delay, msg)
                raise
            delay = min(delay, remaining)
            elapsed_delay += delay
            log.warning(
                "Attempt %d/%d failed (%s); retrying in %.1fs",
                attempt,
                max_attempts,
                msg,
                delay,
            )
            time.sleep(delay)
