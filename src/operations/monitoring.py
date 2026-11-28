"""DigitalOcean Monitoring API — the time series behind the alert emails.

``operationsdo do databases metrics`` answers "what is it doing *now*" by scraping the cluster's
DBaaS Prometheus endpoint. That is the right tool right up until an alert email
lands, because by then the spike is over: an instantaneous reading taken after
the fact shows an idle cluster and tells you nothing about the window that
tripped the alarm.

This module covers the other half. DigitalOcean keeps the history and serves it
from ``/v2/monitoring/metrics/*``, which is the same data its own graphs and
alert policies read. Ask it for the hour around the email and the spike is
right there.

Two families are used here:

``/v2/monitoring/metrics/database/<metric>``
    Managed database clusters, keyed by ``host_id`` (the cluster UUID). Applies
    to every engine — Postgres, MySQL, Redis and Valkey alike — because the
    metrics are about the *node*, not the database software.

``/v2/monitoring/metrics/droplet/<metric>``
    Droplets, keyed by ``host_id`` (the numeric droplet id).

Both answer in Prometheus range-query shape::

    {"status": "success",
     "data": {"resultType": "matrix",
              "result": [{"metric": {...labels...},
                          "values": [[1735689600, "12.5"], ...]}]}}

The label set differs per metric, which is why :func:`series_for` returns every
series and lets the caller pick. CPU in particular comes back split by mode
(user / system / idle / iowait / …) exactly as the Prometheus node exporter
reports it, so "how busy was it" is ``100 - idle`` rather than any single
series — see :func:`cpu_busy_series`.
"""

from __future__ import annotations

import time
from typing import Iterable

import click

#: Database metrics DigitalOcean exposes, mapped to the label a human reads.
#:
#: These are node-level, so they are as valid for a Valkey cluster as for a
#: Postgres one. ``cpu`` is special-cased everywhere because it arrives split
#: by mode; the rest are single-series percentages or gauges.
DB_METRICS = {
    "cpu": "CPU",
    "memory_utilization": "Memory",
    "disk_utilization": "Disk",
    "load_1": "Load (1m)",
    "load_5": "Load (5m)",
    "load_15": "Load (15m)",
    "throughput": "Throughput",
}

#: The subset worth showing in a default overview — enough to explain an alert
#: without printing seven graphs nobody asked for.
DB_OVERVIEW = ("cpu", "memory_utilization", "disk_utilization", "load_1")

#: Blocks for the inline sparkline, lowest to highest.
_BLOCKS = "▁▂▃▄▅▆▇█"


class MonitoringError(click.ClickException):
    """A monitoring query failed in a way worth explaining rather than raising raw."""


def parse_window(since: str) -> int:
    """Turn ``30m`` / ``6h`` / ``2d`` into seconds.

    Accepts a bare number as hours, because that is what people type when they
    are reading an alert email that says "for the last 2 hours".
    """
    text = (since or "").strip().lower()
    if not text:
        raise MonitoringError("Empty time window.")
    if text.isdigit():
        return int(text) * 3600
    value, unit = text[:-1], text[-1]
    factors = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
    if unit not in factors or not value.isdigit() or int(value) <= 0:
        raise MonitoringError(
            f"Cannot read {since!r} as a time window. Use 30m, 6h, 2d or 1w."
        )
    seconds = int(value) * factors[unit]
    if seconds > 30 * 86400:
        raise MonitoringError(
            "DigitalOcean keeps roughly 30 days of metrics; ask for less than that."
        )
    return seconds


def fetch(client, family: str, metric: str, host_id: str, seconds: int) -> list[dict]:
    """Fetch one metric's series over the last ``seconds``.

    ``family`` is ``database`` or ``droplet``. Returns the raw ``result`` list —
    one entry per label set, each with a ``values`` array of ``[unix_ts, "value"]``
    pairs. An empty list means DigitalOcean has no data for that window, which is
    normal for a cluster created minutes ago and is not an error.
    """
    end = int(time.time())
    body = client.get(
        f"/monitoring/metrics/{family}/{metric}",
        params={"host_id": host_id, "start": str(end - seconds), "end": str(end)},
    )
    if body.get("status") not in (None, "success"):
        raise MonitoringError(
            f"DigitalOcean returned status {body.get('status')!r} for {metric}."
        )
    return ((body.get("data") or {}).get("result") or [])


def series_values(series: dict) -> list[tuple[int, float]]:
    """Extract ``[(timestamp, value), ...]`` from one result series.

    Values arrive as strings and may be ``NaN`` where the collector missed a
    scrape; those points are dropped rather than plotted as zero, because a gap
    and a genuine zero mean very different things when reading a CPU graph.
    """
    points: list[tuple[int, float]] = []
    for pair in series.get("values") or []:
        if len(pair) != 2:
            continue
        try:
            value = float(pair[1])
        except (TypeError, ValueError):
            continue
        if value != value:  # NaN
            continue
        points.append((int(pair[0]), value))
    return points


def series_for(result: list[dict], **labels: str) -> list[tuple[int, float]]:
    """Values of the first series whose labels match every ``labels`` pair."""
    for series in result:
        got = series.get("metric") or {}
        if all(got.get(key) == value for key, value in labels.items()):
            return series_values(series)
    return []


def cpu_busy_series(result: list[dict]) -> list[tuple[int, float]]:
    """Percent-busy over time, derived from the per-mode CPU series.

    DigitalOcean reports CPU the way the node exporter does — one series per
    mode, each a percentage of wall time. "Busy" is therefore ``100 - idle``,
    which correctly counts iowait and steal as *not* getting your work done.

    Falls back to summing the non-idle modes when no ``idle`` series is present,
    and to the single series when the metric is not split by mode at all.
    """
    idle = series_for(result, mode="idle")
    if idle:
        return [(ts, max(0.0, 100.0 - value)) for ts, value in idle]

    non_idle = [s for s in result if (s.get("metric") or {}).get("mode") != "idle"]
    if not non_idle:
        return series_values(result[0]) if result else []
    if len(non_idle) == 1:
        return series_values(non_idle[0])

    totals: dict[int, float] = {}
    for series in non_idle:
        for ts, value in series_values(series):
            totals[ts] = totals.get(ts, 0.0) + value
    return sorted(totals.items())


def summarise(points: Iterable[tuple[int, float]]) -> dict | None:
    """Min / max / mean / last, plus when the peak happened.

    The peak's timestamp is the point of the whole exercise: it is what you
    line up against the alert email to confirm you are looking at the same
    event rather than a different one the same afternoon.
    """
    values = [value for _, value in points]
    if not values:
        return None
    peak = max(values)
    peak_ts = next(ts for ts, value in points if value == peak)
    return {
        "min": min(values),
        "max": peak,
        "mean": sum(values) / len(values),
        "last": values[-1],
        "peak_at": peak_ts,
        "points": len(values),
    }


def sparkline(points: list[tuple[int, float]], width: int = 60,
              floor: float | None = None, ceiling: float | None = None) -> str:
    """Render values as a one-line sparkline, bucketed to ``width`` columns.

    Each column is the **maximum** of the samples that fall in it, not the mean.
    A CPU graph exists to show spikes, and averaging them away is precisely the
    failure mode that makes a dashboard say "fine" about a cluster that pinned
    a core for ninety seconds.

    ``floor`` / ``ceiling`` pin the scale — pass ``0`` and ``100`` for
    percentages so that two graphs printed together are comparable, and a flat
    quiet line looks flat instead of being stretched to full height by
    autoscaling.
    """
    if not points:
        return ""
    values = [value for _, value in points]
    if len(values) > width:
        bucket = len(values) / width
        values = [
            max(values[int(i * bucket): max(int((i + 1) * bucket), int(i * bucket) + 1)])
            for i in range(width)
        ]
    low = floor if floor is not None else min(values)
    high = ceiling if ceiling is not None else max(values)
    if high <= low:
        return _BLOCKS[0] * len(values)
    span = high - low
    return "".join(
        _BLOCKS[min(len(_BLOCKS) - 1, max(0, int((value - low) / span * (len(_BLOCKS) - 1) + 0.5)))]
        for value in values
    )


def is_percentage(metric: str) -> bool:
    """Whether a metric is a 0-100 percentage, and so should use a pinned scale."""
    return metric == "cpu" or metric.endswith("_utilization")


def collect_history(client, host_id: str, metrics: Iterable[str],
                    seconds: int, family: str = "database") -> dict[str, list]:
    """Fetch several metrics for one host into ``{metric: [(ts, value), ...]}``."""
    collected: dict[str, list] = {}
    for metric in metrics:
        result = fetch(client, family, metric, host_id, seconds)
        if metric == "cpu":
            collected[metric] = cpu_busy_series(result)
        else:
            collected[metric] = series_values(result[0]) if result else []
    return collected


def history_json(name: str, host_id: str, since: str, collected: dict) -> str:
    """The ``--json`` form: every series plus its summary, ready for jq."""
    import json

    return json.dumps({
        "cluster": name,
        "id": host_id,
        "since": since,
        "metrics": {
            metric: {
                "summary": summarise(points),
                "values": [[ts, value] for ts, value in points],
            }
            for metric, points in collected.items()
        },
    }, indent=2)


def render_history(name: str, host_id: str, since: str, collected: dict) -> None:
    """Print sparklines + peak/avg/now for each collected metric.

    Shared by ``operationsdo do databases history`` and ``operationsdo do redis history`` — they ask the same
    question of the same node-level series, and two copies of this would drift.
    """
    click.echo(f"{name}  ({host_id})   last {since}")
    for metric, points in collected.items():
        label = DB_METRICS.get(metric, metric)
        stats = summarise(points)
        if not stats:
            click.echo(f"\n  {label:14s} no data returned for this window")
            continue
        pct = is_percentage(metric)
        unit = "%" if pct else ""
        spark = sparkline(points, floor=0 if pct else None, ceiling=100 if pct else None)
        peak_at = time.strftime("%Y-%m-%d %H:%M", time.localtime(stats["peak_at"]))
        flag = ""
        if pct and stats["max"] >= 90:
            flag = click.style("  <-- HIGH", fg="red")
        elif pct and stats["max"] >= 75:
            flag = click.style("  (elevated)", fg="yellow")
        click.echo(f"\n  {label}")
        click.echo(f"    {spark}")
        click.echo(
            f"    peak {stats['max']:.1f}{unit} at {peak_at}{flag}"
            f"   avg {stats['mean']:.1f}{unit}"
            f"   now {stats['last']:.1f}{unit}"
            f"   ({stats['points']} samples)"
        )
