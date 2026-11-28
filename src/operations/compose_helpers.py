"""Shared docker compose flags for deployment commands."""

from __future__ import annotations

import re


def pubsub_worker_scale_flag(config: dict[str, str]) -> str:
    """Return `` --scale <service>=N`` for compose up (default: pubsub-worker, N=1).

    ``PUBSUB_WORKER_SERVICE`` names the service(s) to scale. A monorepo suite has one
    worker per app (``budgetapp-worker invoiceapp-worker``) rather than a single
    ``pubsub-worker``, and scaling a service the compose file does not define fails
    the whole deploy with ``no such service``. Accepts a space- or comma-separated
    list; empty disables scaling entirely.
    """
    raw = (config.get("PUBSUB_WORKER_COUNT") or "1").strip()
    if not re.fullmatch(r"[1-9][0-9]*", raw):
        return ""
    services_raw = config.get("PUBSUB_WORKER_SERVICE")
    if services_raw is None:
        services = ["pubsub-worker"]
    else:
        services = [s for s in re.split(r"[,\s]+", services_raw.strip()) if s]
    return "".join(f" --scale {name}={raw}" for name in services)
