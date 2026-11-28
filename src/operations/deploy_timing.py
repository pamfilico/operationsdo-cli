"""Deploy phase timing — console output + optional NDJSON log for slow-deploy diagnosis."""

from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import click

_enabled = False
_log_path: Path | None = None
_run_id = ""
_project = ""
_session_id = os.environ.get("OPS_DEBUG_SESSION", "b77054")


def init(
    *,
    enabled: bool = False,
    log_path: str | Path | None = None,
    run_id: str | None = None,
    project: str = "",
) -> None:
    """Enable timing for the current CLI invocation."""
    global _enabled, _log_path, _run_id, _project
    _enabled = enabled
    _project = project or Path.cwd().name
    _run_id = run_id or f"deploy-{uuid.uuid4().hex[:8]}"
    if log_path:
        _log_path = Path(log_path)
    elif os.environ.get("OPERATIONSDO_TIMING_LOG") or os.environ.get("OPS_TIMING_LOG"):
        _log_path = Path(os.environ.get("OPERATIONSDO_TIMING_LOG") or os.environ["OPS_TIMING_LOG"])
    else:
        _log_path = Path.cwd() / ".ops-deploy-timing.ndjson"
    if enabled:
        _emit(
            "timing_init",
            "Timing enabled",
            {
                "log_path": str(_log_path),
                "project": _project,
                "cwd": str(Path.cwd()),
            },
        )


def enabled() -> bool:
    return _enabled


@contextmanager
def phase(name: str, *, category: str = "general", **data: Any):
    """Time a block; log duration on exit."""
    if not _enabled:
        yield
        return
    start = time.perf_counter()
    _emit(name, "phase_start", {"category": category, **data})
    try:
        yield
    finally:
        elapsed_ms = round((time.perf_counter() - start) * 1000, 1)
        _emit(
            name,
            "phase_complete",
            {"category": category, "elapsed_ms": elapsed_ms, **data},
        )
        click.echo(f"  ⏱  {name}: {elapsed_ms / 1000:.1f}s ({category})")


def event(name: str, message: str, **data: Any) -> None:
    """Log a point-in-time event (no duration)."""
    if not _enabled:
        return
    _emit(name, message, data)


def _emit(location: str, message: str, data: dict[str, Any] | None = None) -> None:
    payload: dict[str, Any] = {
        "sessionId": _session_id,
        "runId": _run_id,
        "timestamp": int(time.time() * 1000),
        "location": location,
        "message": message,
        "data": {
            "project": _project,
            **(data or {}),
        },
    }
    if _log_path is None:
        return
    try:
        _log_path.parent.mkdir(parents=True, exist_ok=True)
        with _log_path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, default=str) + "\n")
    except OSError:
        pass
