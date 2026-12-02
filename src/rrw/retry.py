"""Retry helpers."""
from __future__ import annotations

import logging
import random
import time
from collections.abc import Callable
from typing import TypeVar

log = logging.getLogger(__name__)
T = TypeVar("T")

TRANSIENT_STATUSES = {429, 500, 502, 503, 504}


def is_transient_http_status(status_code: int) -> bool:
    return status_code in TRANSIENT_STATUSES


PERMANENT_MESSAGE_MARKERS = (
    "sign in to confirm",
    "confirm you're not a bot",
    "confirm you\u2019re not a bot",
    "confirm you're human",
    "confirm you\u2019re human",
)


def is_permanent_client_error(exc: BaseException) -> bool:
    """True for HTTP 4xx (except 408/429) such as a bad API key, or a YouTube bot-check; retrying cannot help."""
    text = str(exc).lower()
    if any(m in text for m in PERMANENT_MESSAGE_MARKERS):
        return True
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if code is None:
        resp = getattr(exc, "resp", None)
        code = getattr(resp, "status", None)
    try:
        code = int(code)
    except (TypeError, ValueError):
        return False
    return 400 <= code < 500 and code not in (408, 429)


def retry_with_backoff(
    fn: Callable[[], T],
    *,
    max_attempts: int = 3,
    base_delay: float = 1.5,
    retryable_exceptions: tuple[type[Exception], ...] = (Exception,),
) -> T:
    attempt = 0
    while True:
        attempt += 1
        try:
            return fn()
        except retryable_exceptions as exc:
            if is_permanent_client_error(exc):
                log.error("Not retrying permanent error: %s", exc)
                raise
            if attempt >= max_attempts:
                log.error("Giving up after %d attempts: %s", attempt, exc)
                raise
            delay = base_delay * (2 ** (attempt - 1)) + random.uniform(0, base_delay / 2)
            log.warning("Attempt %d/%d failed (%s); retrying in %.1fs", attempt, max_attempts, exc, delay)
            time.sleep(delay)
