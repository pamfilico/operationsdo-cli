"""``operationsdo queue`` — inspect and export the work queues on a Redis/Valkey cluster.

Talks to operations.do rather than to Redis directly, on purpose. The cluster
credential lives in the client's encrypted rc on the server; going through the
API means this command needs an ``ops_`` key and nothing else, so it works on a
CI runner where no one has a Redis URL to hand.

The one command here that matters is ``export``. A dead-letter queue is the
record of every task that failed and was given up on, and the moment anyone
wants to clear one, the first question is "can I keep a copy". This writes that
copy to a file:

    operationsdo -c <rc> queue export prod_rentapp_dlq --last 5d -o debug/rentapp/dlq

Exports are paged by BYTE BUDGET on the server, because entry sizes differ by
three orders of magnitude — a crawlerapp dead task is a few hundred bytes and a
rentapp one is ~40 KB because it carries a whole email. This walks those pages
and assembles one file.
"""

from __future__ import annotations

import os
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import click
import requests

DEFAULT_API = "https://api.operations.do/api/v1"

#: Stop after this many pages. At 4 MB a page that is 40 GB — far beyond any
#: real queue, and there only so a producer writing faster than we read cannot
#: turn this into an infinite loop.
MAX_PAGES = 10_000

_DURATION = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([dhwm]?)\s*$", re.I)

#: `--last` accepts a duration, not a number of days, because "5d" and "36h"
#: are both things people mean and silently reading "36" as 36 days would be a
#: quiet, wrong answer rather than an error.
_UNIT_DAYS = {"": 1.0, "d": 1.0, "h": 1.0 / 24.0, "w": 7.0, "m": 30.0}


def parse_duration_days(value: str) -> float:
    """`5d` / `36h` / `2w` / `3` -> days as a float."""
    match = _DURATION.match(value or "")
    if not match:
        raise click.BadParameter(
            f"{value!r} is not a duration. Use 5d, 36h, 2w or 3m (bare numbers are days)."
        )
    amount, unit = match.groups()
    days = float(amount) * _UNIT_DAYS[unit.lower()]
    if days <= 0:
        raise click.BadParameter("Duration must be greater than zero.")
    return days


def _api_base(config: dict) -> str:
    return (config.get("OPERATIONS_API_URL") or DEFAULT_API).rstrip("/").removesuffix(
        "/api/v1"
    ) + "/api/v1"


def _headers(config: dict, token: str | None) -> dict:
    # rc key first; else the short-lived key `operationsdo admin token -- …` put in the environment
    token = (token or config.get("OPERATIONS_API_KEY") or config.get("SAAS_TOKEN")
             or (os.environ.get("OPERATIONS_ADMIN_TOKEN") or "").strip() or None)
    if not token:
        raise click.ClickException(
            "No operations.do credential. Put OPERATIONS_API_KEY in the rc "
            "(`ops_...`, scoped clients:read), or pass --token."
        )
    header = "X-API-Key" if token.startswith("ops_") else "SAAS-TOKEN"
    return {header: token, "Content-Type": "application/json"}


def _post(url: str, headers: dict, payload: dict, timeout: int = 180):
    try:
        resp = requests.post(url, headers=headers, data=json.dumps(payload), timeout=timeout)
    except requests.RequestException as exc:
        raise click.ClickException(f"Could not reach operations.do: {exc}") from exc
    if resp.status_code == 401:
        raise click.ClickException(
            "operations.do rejected the token. Check OPERATIONS_API_KEY in the rc."
        )
    body = {}
    try:
        body = resp.json()
    except ValueError:
        pass
    if resp.status_code >= 400 or body.get("error"):
        message = body.get("ui_message") or body.get("message") or resp.text[:200]
        raise click.ClickException(f"operations.do: {message}")
    return body.get("data")


def _human(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return "?"
    for unit in ("B", "KB", "MB", "GB"):
        if abs(n) < 1024 or unit == "GB":
            return f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


@click.group(name="queue")
def queue_group():
    """Work queues and dead-letter queues on a Redis/Valkey cluster."""


@queue_group.command("list")
@click.option("--database", "database_id", required=True,
              help="Cluster row id, or its name (e.g. redistest).")
@click.option("--token", default=None)
@click.option("--dead-letter", "dead_only", is_flag=True,
              help="Only dead-letter queues.")
@click.pass_context
def queue_list(ctx, database_id, token, dead_only):
    """Every queue on a cluster, with its depth and who declared it."""
    config = ctx.obj.get("config") or {}
    base, headers = _api_base(config), _headers(config, token)
    data = _post(f"{base}/databases/redis/{database_id}/doctor/queues", headers, {}) or {}

    rows = data.get("queues") or []
    if dead_only:
        rows = [r for r in rows
                if (r.get("role") or "").lower().find("dead") >= 0
                or re.search(r"(^|[_:.-])dlq([_:.-]|$)|_dlq$", r["key"], re.I)]

    click.echo(f"{'QUEUE':38} {'DEPTH':>9}  {'TYPE':7} OWNER")
    for row in rows:
        owner = row.get("app") or "unowned"
        role = row.get("role") or ""
        env = row.get("environment") or ""
        label = f"{owner} {env}/{role}".strip().rstrip("/")
        click.echo(f"{row['key'][:38]:38} {(row.get('depth') or 0):>9,}  "
                   f"{row.get('type', '?'):7} {label}")
    click.echo(f"\n{data.get('declared_count', 0)} declared, "
               f"{data.get('undeclared_count', 0)} unowned, "
               f"{data.get('total_depth', 0):,} items waiting.")


@queue_group.command("export")
@click.argument("key")
@click.option("--database", "database_id", required=True,
              help="Cluster row id, or its name (e.g. redistest).")
@click.option("--last", "last", default=None,
              help="Only entries from the last N — 5d, 36h, 2w. Omit for the whole queue.")
@click.option("--older-than", "older_than", default=None,
              help="Only entries OLDER than this — the ones a trim would delete.")
@click.option("--order", type=click.Choice(["newest", "oldest"]), default="newest",
              show_default=True, help="Order entries are written in.")
@click.option("-o", "--out", "out", default=".",
              help="Directory to write into, or a path ending in .json.")
@click.option("--token", default=None)
@click.option("--dry-run", is_flag=True, help="Report what would be written, write nothing.")
@click.pass_context
def queue_export(ctx, key, database_id, last, older_than, order, out, token, dry_run):
    """Write a queue's entries to a JSON file.

    \b
      operationsdo -c <rc> queue export prod_rentapp_dlq --database redistest \\
          --last 5d --order newest -o debug/rentapp/dlq

    The file carries the entries plus what they are: which queue, which cluster,
    the filter that produced it and when it was taken. A dump with no provenance
    is unusable a month later, and a month later is when anyone opens it.
    """
    if last and older_than:
        raise click.BadParameter(
            "--last and --older-than are opposite ends of the same queue. Pass one."
        )

    config = ctx.obj.get("config") or {}
    base, headers = _api_base(config), _headers(config, token)
    endpoint = f"{base}/databases/redis/{database_id}/doctor/queues"

    newer_days = parse_duration_days(last) if last else None
    older_days = parse_duration_days(older_than) if older_than else None
    window = {}
    if newer_days is not None:
        window["newer_than_days"] = newer_days
    if older_days is not None:
        window["older_than_days"] = older_days

    # Ask first. The server samples entries inside the window to size the file,
    # which is what turns "this might be big" into a number before anything is
    # fetched — the same reason the dashboard previews before it downloads.
    preview = _post(f"{endpoint}/export/preview", headers, {"key": key, **window}) or {}
    if not preview.get("ordered", True):
        raise click.ClickException(
            f"Cannot filter {key} by age: {preview.get('reason')}. "
            "Export the whole queue instead (omit --last / --older-than)."
        )

    matched, total = preview.get("matched", 0), preview.get("total", 0)
    scope = last and f"last {last}" or older_than and f"older than {older_than}" or "whole queue"
    click.echo(f"{key} on {preview.get('cluster_name') or database_id}")
    click.echo(f"  {matched:,} of {total:,} entries ({scope}), "
               f"~{preview.get('estimated_bytes_human') or '?'}, "
               f"{preview.get('pages', 1)} request(s), {order} first")

    if not matched:
        click.echo("Nothing matches — nothing written.")
        return

    # Resolve the destination before fetching, so a bad path fails in a second
    # rather than after a hundred megabytes.
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    suffix = (f"-last-{last}" if last else f"-older-than-{older_than}" if older_than else "")
    target = Path(out).expanduser()
    if target.suffix == ".json":
        destination = target
    else:
        destination = target / f"{key}{suffix}-{stamp}.json"

    if dry_run:
        click.echo(f"[dry-run] would write {destination}")
        return

    destination.parent.mkdir(parents=True, exist_ok=True)

    entries: list = []
    offset = 0
    with click.progressbar(length=matched, label="  fetching") as bar:
        for _page in range(MAX_PAGES):
            page = _post(endpoint + "/export", headers,
                         {"key": key, "offset": offset, "order": order, **window}) or {}
            got = page.get("entries") or []
            entries.extend(got)
            bar.update(len(got))
            offset = page.get("next_offset", offset)
            if page.get("exhausted") or not got:
                break

    document = {
        "queue": key,
        "cluster": preview.get("cluster_name"),
        "exported_at": datetime.now(timezone.utc).isoformat(),
        "order": order,
        "filter": window or None,
        "count": len(entries),
        # What the queue held at the time, so a partial export is obviously
        # partial rather than looking like the whole thing.
        "queue_total_at_export": total,
        "entries": entries,
    }
    destination.write_text(json.dumps(document, indent=2, default=str), encoding="utf-8")
    size = destination.stat().st_size
    click.echo(f"\n✓ {len(entries):,} entries -> {destination} ({_human(size)})")
    if len(entries) < matched:
        click.echo(f"  NOTE: expected {matched:,}; the queue changed while reading.")
