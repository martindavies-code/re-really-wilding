"""Hardened subprocess execution with resolved executables and explicit timeouts."""

from __future__ import annotations

import shutil
import subprocess
from collections.abc import Sequence

from .errors import MediaToolError


def resolve_executable(name: str) -> str:
    """Resolve an executable on PATH or raise MediaToolError."""
    resolved = shutil.which(name)
    if resolved is None:
        raise MediaToolError(f"Required tool(s) not found on PATH: {name}")
    return resolved


def run_command(
    cmd: Sequence[str],
    *,
    timeout_sec: float,
    label: str,
) -> subprocess.CompletedProcess[str]:
    """Run a command without a shell and enforce a strict timeout."""
    args = list(cmd)
    try:
        return subprocess.run(
            args,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_sec,
            shell=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise MediaToolError(f"{label} timed out after {timeout_sec:.0f}s") from exc
    except OSError as exc:
        raise MediaToolError(f"Could not launch {label}: {exc}") from exc
