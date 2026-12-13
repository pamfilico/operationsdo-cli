"""``operationsdo do redis`` — managed Redis and Valkey clusters.

Why a separate group from ``operationsdo do databases``
------------------------------------
``operationsdo do databases`` grew up around Postgres and most of it assumes that: connection
pools, database users, ``pg_stat`` connection counts, a price table of Postgres
plans. Point those at a Redis cluster and they either error or, worse, answer
confidently about something that does not exist.

The questions you actually ask a Redis cluster are different ones, and they are
the questions that decide whether it is about to hurt:

* how close is it to ``maxmemory``, because Redis does not degrade gracefully —
  it evicts, or starts refusing writes, depending on the policy
* is it evicting *already*, which turns a cache into a lossy cache silently
* what is the hit rate, because a collapsing hit rate is what precedes the
  load arriving at the database behind it
* how many clients are connected, against a plan limit nobody remembers

DigitalOcean has no Redis-specific v2 API beyond the generic cluster object, so
the live numbers come from the same DBaaS Prometheus endpoint ``operationsdo do databases metrics``
scrapes (``<host>:9273``), where a Redis node publishes the telegraf ``redis``
input's metrics alongside the node ones. History comes from the monitoring API,
which is node-level and so works for these clusters unchanged.

**On metric names.** The exact series a given DBaaS version publishes are not
contractual, so nothing here fails when one is missing: a summary field shows
``?`` rather than inventing a number, and ``operationsdo do redis raw`` prints whatever the
node actually exposed. When a field reads ``?`` and you need it, look in ``raw``
for what it is called on that cluster.

    operationsdo do redis list
    operationsdo do redis metrics shopapp-redis
    operationsdo do redis history shopapp-redis --since 24h
    operationsdo do redis raw shopapp-redis --grep memory
"""

from __future__ import annotations

import base64
import fnmatch
import json
import os
import re
import tempfile

import click
import requests

from operations import monitoring
from operations.do_client import client_from_ctx

# The DBaaS Prometheus scrape. It lived in `databases.py` until `do databases` moved onto
# operations.do (0.69.0); `do redis` still reads DigitalOcean directly, so it is kept here.

def _cluster_ca_file(client, cluster_id) -> str:
    """The cluster's CA certificate (``GET /databases/<id>/ca``) in a temp file, for TLS verification."""
    ca = ((client.get(f"/databases/{cluster_id}/ca") or {}).get("ca") or {}).get("certificate")
    if not ca:
        raise click.ClickException(f"DigitalOcean returned no CA certificate for cluster {cluster_id}.")
    fd, path = tempfile.mkstemp(prefix="do-db-ca-", suffix=".pem")
    with os.fdopen(fd, "wb") as fh:
        fh.write(base64.b64decode(ca))
    return path


def _cluster_id_for_host(client, host) -> str:
    for c in client.paginate("/databases", "databases"):
        hosts = {(c.get("connection") or {}).get("host"), (c.get("private_connection") or {}).get("host")}
        hosts |= {e.get("host") for e in c.get("metrics_endpoints") or []}
        if host in hosts:
            return c["id"]
    raise click.ClickException(f"No managed database cluster has host {host}.")


def _scrape_dbaas_prometheus(client, host):
    """Scrape a cluster's DBaaS Prometheus endpoint (host:9273) using the account-wide
    metrics credentials from /databases/metrics/credentials. Returns {name: {labels: float}}.

    The credentials are account-wide, so the endpoint's certificate is verified against the
    cluster's own CA. ``OPERATIONSDO_DB_METRICS_INSECURE=1`` skips that (DigitalOcean's curl example
    uses ``-k``) — only for a cluster whose certificate does not verify."""
    cr = client.get("/databases/metrics/credentials").get("credentials") or {}
    user, pw = cr.get("basic_auth_username"), cr.get("basic_auth_password")
    if not user:
        raise click.ClickException("No DBaaS metrics credentials on this account.")
    insecure = os.environ.get("OPERATIONSDO_DB_METRICS_INSECURE") == "1"
    ca_file = None if insecure else _cluster_ca_file(client, _cluster_id_for_host(client, host))
    try:
        resp = requests.get(f"https://{host}:9273/metrics", auth=(user, pw), timeout=20,
                            verify=False if insecure else ca_file)
    except requests.exceptions.SSLError as exc:
        raise click.ClickException(
            f"{host}:9273 did not present a certificate signed by the cluster's CA — not sending the "
            f"metrics credentials. Set OPERATIONSDO_DB_METRICS_INSECURE=1 to skip the check. ({exc})")
    finally:
        if ca_file:
            os.unlink(ca_file)
    if resp.status_code != 200:
        raise click.ClickException(f"Metrics scrape failed ({resp.status_code}) for {host}:9273")
    out = {}
    line_re = re.compile(r"^([a-z_]+)\{([^}]*)\}\s+([0-9.eE+-]+)")
    for line in resp.text.splitlines():
        if line.startswith("#"):
            continue
        m = line_re.match(line)
        if not m:
            continue
        try:
            out.setdefault(m.group(1), {})[m.group(2)] = float(m.group(3))
        except ValueError:
            pass
    return out


#: Engine identifiers DigitalOcean uses for the Redis-compatible offerings.
#: ``valkey`` is the fork DigitalOcean moved to for new clusters; both speak the
#: same protocol and publish the same metrics, so everything here covers both.
REDIS_ENGINES = ("redis", "valkey")

#: Candidate metric names per reading, tried in order. More than one because the
#: telegraf redis input has renamed fields across versions and DigitalOcean does
#: not pin which it runs — the first that exists wins, and if none do the field
#: is reported as unknown rather than guessed.
_FIELDS = {
    "used_memory": ("redis_used_memory", "redis_memory_used_bytes"),
    "maxmemory": ("redis_maxmemory", "redis_memory_max_bytes"),
    "used_memory_rss": ("redis_used_memory_rss", "redis_memory_used_rss_bytes"),
    "clients": ("redis_clients", "redis_connected_clients"),
    "blocked_clients": ("redis_blocked_clients",),
    "hits": ("redis_keyspace_hitrate",),
    "keyspace_hits": ("redis_keyspace_hits",),
    "keyspace_misses": ("redis_keyspace_misses",),
    "evicted_keys": ("redis_evicted_keys",),
    "expired_keys": ("redis_expired_keys",),
    "ops_per_sec": ("redis_instantaneous_ops_per_sec",),
    "total_connections": ("redis_total_connections_received",),
    "rejected_connections": ("redis_rejected_connections",),
    "uptime": ("redis_uptime", "redis_uptime_ns"),
}


def _first(metrics: dict, names: tuple[str, ...]):
    """First present value among ``names``, or ``None`` if the node has none."""
    for name in names:
        bucket = metrics.get(name)
        if bucket:
            return next(iter(bucket.values()))
    return None


def _human_bytes(value) -> str:
    """Bytes as a human-readable size; ``?`` when the metric was absent."""
    if value is None:
        return "?"
    size = float(value)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(size) < 1024 or unit == "TB":
            return f"{size:.1f} {unit}" if unit != "B" else f"{int(size)} B"
        size /= 1024
    return f"{size:.1f} TB"


def _resolve_redis(client, ref: str):
    """Resolve a cluster reference and refuse anything that is not Redis-shaped.

    Refusing loudly matters: ``operationsdo do redis metrics`` pointed at a Postgres cluster
    would scrape successfully and then report every Redis field as ``?``, which
    reads like a broken cluster rather than the wrong command.
    """
    clusters = client.paginate("/databases", "databases")
    match = next((c for c in clusters if c.get("id") == ref or c.get("name") == ref), None)
    if not match:
        known = ", ".join(
            c.get("name", "?") for c in clusters if c.get("engine") in REDIS_ENGINES
        )
        raise click.ClickException(
            f"No managed database matching {ref!r}. "
            f"Redis/Valkey clusters on this account: {known or 'none'}."
        )
    engine = match.get("engine")
    if engine not in REDIS_ENGINES:
        raise click.ClickException(
            f"{match.get('name')} is a {engine!r} cluster, not Redis or Valkey. "
            f"Use `operationsdo do databases metrics {match.get('name')}` instead."
        )
    return match


@click.group("redis")
@click.pass_context
def redis_group(ctx):
    """Inspect managed Redis / Valkey clusters (memory, evictions, hit rate)."""


@redis_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API objects.")
@click.pass_context
def list_redis(ctx, as_json):
    """List Redis and Valkey clusters, with the eviction policy each runs.

    The eviction policy is on this list rather than buried in a detail view
    because it decides what a full cluster *does*: `noeviction` starts refusing
    writes, while an `allkeys-*` policy quietly throws data away. Which of those
    your cache does under pressure is worth knowing before it happens.
    """
    client = client_from_ctx(ctx)
    clusters = [c for c in client.paginate("/databases", "databases")
                if c.get("engine") in REDIS_ENGINES]
    if as_json:
        click.echo(json.dumps(clusters, indent=2))
        return
    if not clusters:
        click.echo("No Redis or Valkey clusters on this account.")
        return
    click.echo(f"{'NAME':24s}  {'ENGINE':7s}  {'SIZE':18s}  {'REGION':8s}  {'EVICTION':18s}  STATUS")
    for cluster in clusters:
        policy = "?"
        try:
            policy = (client.get(f"/databases/{cluster['id']}/eviction_policy")
                      .get("eviction_policy") or "?")
        except click.ClickException:
            # Not fatal: an older cluster or a read-scoped token can refuse this
            # one sub-resource while the list itself is perfectly good.
            pass
        click.echo(
            f"{cluster.get('name', '?')[:24]:24s}  {cluster.get('engine', '?'):7s}  "
            f"{cluster.get('size', '?')[:18]:18s}  {cluster.get('region', '?'):8s}  "
            f"{policy[:18]:18s}  {cluster.get('status', '?')}"
        )
    click.echo(f"\n{len(clusters)} cluster(s). `operationsdo do redis metrics <name>` for live numbers.")


@redis_group.command("metrics")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit parsed values as JSON.")
@click.pass_context
def redis_metrics(ctx, cluster, as_json):
    """Live memory, clients, hit rate and evictions for a Redis / Valkey cluster.

        operationsdo do redis metrics shopapp-redis

    Read the memory line first. Redis has no useful behaviour at 100% — it
    either evicts or refuses writes — so the headroom number is the one that
    predicts an incident, and evictions above zero mean it already happened.
    """
    client = client_from_ctx(ctx)
    match = _resolve_redis(client, cluster)
    host = (match.get("connection") or {}).get("host")
    if not host:
        raise click.ClickException(f"Cluster {match.get('name')} has no connection host.")

    scraped = _scrape_dbaas_prometheus(client, host)
    values = {key: _first(scraped, names) for key, names in _FIELDS.items()}

    used, maxmem = values["used_memory"], values["maxmemory"]
    # A maxmemory of 0 means "unlimited" in Redis, which on a managed plan means
    # bounded by the node's RAM instead — so a percentage would be a fiction.
    mem_pct = (used / maxmem * 100.0) if used and maxmem else None

    hits, misses = values["keyspace_hits"], values["keyspace_misses"]
    hit_rate = values["hits"]
    if hit_rate is None and hits is not None and misses is not None and (hits + misses):
        hit_rate = hits / (hits + misses) * 100.0
    elif hit_rate is not None and hit_rate <= 1.0:
        hit_rate *= 100.0  # some builds publish a 0-1 ratio

    node_mem = _first(scraped, ("mem_used_percent",))
    node_cpu_idle = _first(scraped, ("cpu_usage_idle",))

    payload = {
        "cluster": match.get("name"), "id": match.get("id"),
        "engine": match.get("engine"), "size": match.get("size"),
        "used_memory_bytes": used, "maxmemory_bytes": maxmem,
        "memory_percent": mem_pct,
        "connected_clients": values["clients"],
        "blocked_clients": values["blocked_clients"],
        "hit_rate_percent": hit_rate,
        "keyspace_hits": hits, "keyspace_misses": misses,
        "evicted_keys": values["evicted_keys"], "expired_keys": values["expired_keys"],
        "ops_per_sec": values["ops_per_sec"],
        "rejected_connections": values["rejected_connections"],
        "node_memory_percent": node_mem,
        "node_cpu_percent": (100.0 - node_cpu_idle) if node_cpu_idle is not None else None,
    }
    if as_json:
        click.echo(json.dumps(payload, indent=2))
        return

    def number(value, suffix=""):
        return "?" if value is None else f"{value:,.0f}{suffix}"

    click.echo(f"{match.get('name')}  ({match.get('engine')}, {match.get('size')})")
    click.echo("")
    if mem_pct is not None:
        flag = ""
        if mem_pct >= 90:
            flag = click.style("  <-- HIGH, evicting or refusing writes soon", fg="red")
        elif mem_pct >= 75:
            flag = click.style("  (elevated)", fg="yellow")
        click.echo(f"  Memory       {_human_bytes(used)} / {_human_bytes(maxmem)}"
                   f"  ({mem_pct:.1f}%){flag}")
    else:
        click.echo(f"  Memory       {_human_bytes(used)} used"
                   f"  (no maxmemory set — bounded by the node's RAM)")
    if values["used_memory_rss"] is not None:
        click.echo(f"  RSS          {_human_bytes(values['used_memory_rss'])}")

    click.echo(f"  Clients      {number(values['clients'])} connected"
               + (f", {number(values['blocked_clients'])} blocked"
                  if values["blocked_clients"] else ""))
    click.echo(f"  Throughput   {number(values['ops_per_sec'])} ops/sec")
    if hit_rate is not None:
        note = click.style("   <-- cache is barely helping", fg="yellow") if hit_rate < 50 else ""
        click.echo(f"  Hit rate     {hit_rate:.1f}%{note}")

    evicted = values["evicted_keys"]
    if evicted:
        click.echo(click.style(
            f"  Evicted      {number(evicted)} keys — the cluster has been over its limit",
            fg="yellow"))
    else:
        click.echo(f"  Evicted      {number(evicted)} keys")
    if values["expired_keys"] is not None:
        click.echo(f"  Expired      {number(values['expired_keys'])} keys (normal TTL churn)")
    if values["rejected_connections"]:
        click.echo(click.style(
            f"  Rejected     {number(values['rejected_connections'])} connections"
            f" — the client limit was hit", fg="red"))

    click.echo("")
    if payload["node_cpu_percent"] is not None:
        click.echo(f"  Node CPU     {payload['node_cpu_percent']:5.1f}%")
    if node_mem is not None:
        click.echo(f"  Node memory  {node_mem:5.1f}%")
    click.echo("\n  `operationsdo do redis history <cluster>` for the same over time,"
               " `operationsdo do redis raw <cluster>` for every metric.")


@redis_group.command("history")
@click.argument("cluster")
@click.option("--since", default="6h", show_default=True,
              help="How far back to look: 30m, 6h, 2d, 1w.")
@click.option("--metric", "metrics", multiple=True,
              type=click.Choice(sorted(monitoring.DB_METRICS)),
              help="Metric to plot; repeatable.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def redis_history(ctx, cluster, since, metrics, as_json):
    """Plot a Redis / Valkey cluster's node metrics over time.

    Same series and same caveat as `operationsdo do databases history`: these are node metrics, so
    this answers "was the box busy", not "was Redis busy". For Redis's own
    counters use `operationsdo do redis metrics`, which reads them live.
    """
    client = client_from_ctx(ctx)
    match = _resolve_redis(client, cluster)
    collected = monitoring.collect_history(
        client, match["id"], list(metrics) or list(monitoring.DB_OVERVIEW),
        monitoring.parse_window(since),
    )
    if as_json:
        click.echo(monitoring.history_json(match["name"], match["id"], since, collected))
        return
    monitoring.render_history(match["name"], match["id"], since, collected)


@redis_group.command("raw")
@click.argument("cluster")
@click.option("--grep", default=None,
              help="Only metrics whose name matches this substring or glob.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def redis_raw(ctx, cluster, grep, as_json):
    """Dump every metric the cluster's node publishes.

    The escape hatch for when `operationsdo do redis metrics` shows `?`: DigitalOcean does
    not promise a stable set of telegraf fields, so this prints what the node
    actually exposed rather than what this tool expected to find.

        operationsdo do redis raw shopapp-redis --grep '*memory*'
    """
    client = client_from_ctx(ctx)
    match = _resolve_redis(client, cluster)
    host = (match.get("connection") or {}).get("host")
    scraped = _scrape_dbaas_prometheus(client, host)

    if grep:
        pattern = grep if any(ch in grep for ch in "*?[") else f"*{grep}*"
        scraped = {k: v for k, v in scraped.items() if fnmatch.fnmatch(k, pattern)}

    if as_json:
        click.echo(json.dumps(scraped, indent=2, sort_keys=True))
        return
    if not scraped:
        click.echo(f"No metrics matched{f' {grep!r}' if grep else ''}.")
        return
    for name in sorted(scraped):
        for labels, value in sorted(scraped[name].items()):
            suffix = f"  {{{labels}}}" if labels else ""
            click.echo(f"{name:44s} {value:>18,.4f}{suffix}")
    click.echo(f"\n{len(scraped)} metric name(s) on {match.get('name')}.")
