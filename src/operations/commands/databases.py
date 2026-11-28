"""DigitalOcean Managed Database commands — the ``doctl databases`` replacement.

Why these exist
---------------
A managed database's **trusted sources** are the quietest way to break a
migration. While an app runs on App Platform the app itself is the trusted
source; move it to a droplet and, if the cluster has any firewall rules at all,
the droplet is not on the list and every connection is refused — with a timeout
rather than an obvious permission error, which makes it look like a network
problem for a while.

So check before cutting over::

    operationsdo do databases list                        # find the cluster
    operationsdo do databases firewall <cluster-id>       # empty list => open to all (password+TLS only)
    operationsdo do databases allow-droplet <cluster-id> --droplet <name-or-id>

An empty rule set means DigitalOcean is *not* restricting by source; the cluster
is reachable from anywhere with the password over TLS. That is how many clusters
are actually configured, and it is why a migration can appear to "just work" —
right up until it meets one that is locked down.

There is no ``/sdk/databases`` endpoint on operations.do, so these talk to the
DigitalOcean v2 API directly via :mod:`operations.do_client`.
"""

from __future__ import annotations

import base64
import json
import os
import re
import tempfile
import time

import click
import requests

from operations import monitoring
from operations.do_client import client_from_ctx


#: Rule kinds DigitalOcean accepts in a database firewall ("trusted sources").
RULE_TYPES = ("droplet", "k8s", "ip_addr", "tag", "app")


def _find_droplet_id(client, ref: str) -> str:
    """Resolve a droplet name or id to an id string.

    Accepting the name matters in practice — the droplet id is not something
    anyone has to hand, whereas the name is right there in ``operationsdo do apps list`` /
    the DigitalOcean UI.
    """
    if ref.isdigit():
        return ref
    matches = [d for d in client.paginate("/droplets", "droplets") if d.get("name") == ref]
    if not matches:
        raise click.ClickException(f"No droplet named {ref!r} on this account.")
    if len(matches) > 1:
        ids = ", ".join(str(d.get("id")) for d in matches)
        raise click.ClickException(f"Several droplets are named {ref!r} ({ids}); pass the id.")
    return str(matches[0]["id"])


@click.group("db")
@click.pass_context
def databases_group(ctx):
    """Inspect managed databases and their trusted sources (replaces `doctl databases`)."""


@databases_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API objects.")
@click.pass_context
def list_databases(ctx, as_json):
    """List managed database clusters."""
    client = client_from_ctx(ctx)
    clusters = client.paginate("/databases", "databases")
    if as_json:
        click.echo(json.dumps(clusters, indent=2))
        return
    if not clusters:
        click.echo("No managed databases on this account.")
        return
    click.echo(f"{'ID':38s}  {'NAME':24s}  {'ENGINE':8s}  {'REGION':8s}  STATUS")
    for cluster in clusters:
        click.echo(
            f"{cluster.get('id', '?'):38s}  {cluster.get('name', '?'):24s}  "
            f"{cluster.get('engine', '?'):8s}  {cluster.get('region', '?'):8s}  "
            f"{cluster.get('status', '?')}"
        )


@databases_group.command("firewall")
@click.argument("cluster_id")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API objects.")
@click.pass_context
def show_firewall(ctx, cluster_id, as_json):
    """Show a cluster's trusted sources.

    An EMPTY list is not a misconfiguration — it means no source restriction, so
    the cluster accepts connections from anywhere that has the password, over
    TLS. A NON-empty list means every client must be named explicitly, and a new
    droplet will be refused until it is added.
    """
    client = client_from_ctx(ctx)
    rules = client.get(f"/databases/{cluster_id}/firewall").get("rules") or []
    if as_json:
        click.echo(json.dumps(rules, indent=2))
        return
    if not rules:
        click.echo("No trusted-source rules — the cluster is not restricted by source.")
        click.echo("(Reachable from anywhere with the password over TLS.)")
        return
    click.echo(f"{'TYPE':10s}  {'VALUE':40s}  UUID")
    for rule in rules:
        click.echo(f"{rule.get('type', '?'):10s}  {rule.get('value', '?'):40s}  {rule.get('uuid', '')}")


@databases_group.command("allow-droplet")
@click.argument("cluster_id")
@click.option("--droplet", "droplet_ref", required=True, help="Droplet name or id to trust.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def allow_droplet(ctx, cluster_id, droplet_ref, yes):
    """Add a droplet to a cluster's trusted sources.

    Run this BEFORE pointing an app on that droplet at the database, otherwise
    the first deploy fails with connection timeouts.

    Note the API replaces the whole rule set on write, so this reads the current
    rules, appends, and writes back — never send a bare list or you will silently
    revoke everything else's access.
    """
    client = client_from_ctx(ctx)
    droplet_id = _find_droplet_id(client, droplet_ref)
    existing = client.get(f"/databases/{cluster_id}/firewall").get("rules") or []

    if any(r.get("type") == "droplet" and str(r.get("value")) == droplet_id for r in existing):
        click.echo(f"Droplet {droplet_id} is already a trusted source. Nothing to do.")
        return

    if not existing:
        click.echo(
            "This cluster currently has NO trusted-source rules, i.e. it is open to any "
            "client with the password. Adding a rule switches it to allow-list mode and "
            "will BLOCK every other client that is not listed."
        )

    # Read-modify-write: PUT replaces the entire rule set.
    rules = [{"type": r["type"], "value": str(r["value"])} for r in existing]
    rules.append({"type": "droplet", "value": droplet_id})

    click.echo(f"rules: {len(existing)} -> {len(rules)} (adding droplet {droplet_id})")
    if ctx.obj.get("dry_run"):
        click.echo("[dry-run] would PUT the updated firewall")
        return
    if not yes:
        click.confirm(f"Add droplet {droplet_id} to {cluster_id} trusted sources?", abort=True)

    client.put(f"/databases/{cluster_id}/firewall", {"rules": rules})
    click.echo("Updated. Verify with: operationsdo do databases firewall " + cluster_id)


@databases_group.command("deny-droplet")
@click.argument("cluster_id")
@click.option("--droplet", "droplet_ref", required=True, help="Droplet name or id to remove.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def deny_droplet(ctx, cluster_id, droplet_ref, yes):
    """Remove a droplet from a cluster's trusted sources (decommissioning)."""
    client = client_from_ctx(ctx)
    droplet_id = _find_droplet_id(client, droplet_ref)
    existing = client.get(f"/databases/{cluster_id}/firewall").get("rules") or []
    remaining = [
        r for r in existing
        if not (r.get("type") == "droplet" and str(r.get("value")) == droplet_id)
    ]
    if len(remaining) == len(existing):
        click.echo(f"Droplet {droplet_id} is not a trusted source. Nothing to do.")
        return

    click.echo(f"rules: {len(existing)} -> {len(remaining)} (removing droplet {droplet_id})")
    if ctx.obj.get("dry_run"):
        click.echo("[dry-run] would PUT the updated firewall")
        return
    if not yes:
        click.confirm(f"Remove droplet {droplet_id} from {cluster_id} trusted sources?", abort=True)

    client.put(
        f"/databases/{cluster_id}/firewall",
        {"rules": [{"type": r["type"], "value": str(r["value"])} for r in remaining]},
    )
    click.echo("Updated. Verify with: operationsdo do databases firewall " + cluster_id)


def _resolve_cluster(client, ref):
    clusters = client.paginate("/databases", "databases")
    match = next((c for c in clusters if c.get("id") == ref or c.get("name") == ref), None)
    if not match:
        raise click.ClickException(f"No managed database matching {ref!r} (try `operationsdo do databases list`).")
    conn = match.get("connection") or {}
    return match["id"], match.get("name"), conn.get("host"), conn.get("port")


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


def _pick(metrics, name, label_substr=None):
    for labels, val in (metrics.get(name) or {}).items():
        if label_substr is None or label_substr in labels:
            return val
    return None


@databases_group.command("metrics")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit parsed metric values as JSON.")
@click.pass_context
def cluster_metrics(ctx, cluster, as_json):
    """Show live CPU / memory / disk / load for a managed DB cluster.

    Reads DigitalOcean's DBaaS Prometheus endpoint (the same data behind the
    'CPU is running high' email alerts). CLUSTER is an id or name (see `operationsdo do databases list`).

        operationsdo do databases metrics pgcluster1
    """
    client = client_from_ctx(ctx)
    cid, name, host, port = _resolve_cluster(client, cluster)
    if not host:
        raise click.ClickException(f"Cluster {name} has no connection host.")
    m = _scrape_dbaas_prometheus(client, host)
    idle = _pick(m, "cpu_usage_idle", "cpu-total")
    cpu_pct = (100.0 - idle) if idle is not None else None
    n_cpus = _pick(m, "system_n_cpus")
    mem_pct = _pick(m, "mem_used_percent")
    disk_pct = _pick(m, "disk_used_percent")
    load1 = _pick(m, "system_load1")
    load5 = _pick(m, "system_load5")
    io_util = _pick(m, "diskio_io_util")
    if as_json:
        click.echo(json.dumps({"cluster": name, "id": cid, "n_cpus": n_cpus,
            "cpu_percent": cpu_pct, "mem_used_percent": mem_pct, "disk_used_percent": disk_pct,
            "load1": load1, "load5": load5, "disk_io_util_percent": io_util}, indent=2))
        return
    def bar(pct):
        if pct is None:
            return "?"
        flag = "  <-- HIGH" if pct >= 90 else ("  (elevated)" if pct >= 75 else "")
        return f"{pct:5.1f}%{flag}"
    click.echo(f"{name}  ({cid})   cpus={int(n_cpus) if n_cpus else '?'}")
    click.echo(f"  CPU        {bar(cpu_pct)}")
    click.echo(f"  Memory     {bar(mem_pct)}")
    click.echo(f"  Disk       {bar(disk_pct)}")
    if load1 is not None:
        click.echo(f"  Load       {load1:.2f} (1m)" + (f" / {load5:.2f} (5m)" if load5 is not None else ""))
    if io_util is not None:
        click.echo(f"  Disk I/O   {io_util:5.1f}% util")


@databases_group.command("history")
@click.argument("cluster")
@click.option("--since", default="6h", show_default=True,
              help="How far back to look: 30m, 6h, 2d, 1w.")
@click.option("--metric", "metrics", multiple=True,
              type=click.Choice(sorted(monitoring.DB_METRICS)),
              help="Metric to plot; repeatable. Default: cpu, memory, disk, load.")
@click.option("--json", "as_json", is_flag=True, help="Emit the series as JSON.")
@click.pass_context
def cluster_history(ctx, cluster, since, metrics, as_json):
    """Plot a managed DB cluster's metrics OVER TIME — what the alert email saw.

    `operationsdo do databases metrics` reads the cluster's current state, which is the wrong tool
    once an alert has fired: by the time you read the mail the spike is over and
    an instantaneous sample shows an idle cluster. This reads DigitalOcean's
    stored history instead — the same series its own graphs and alert policies
    use — so the spike is still there to look at.

    Works on any engine (Postgres, MySQL, Redis, Valkey): these are node
    metrics, not database-software metrics.

        operationsdo do databases history shopappprod --since 24h
        operationsdo do databases history shopappprod --since 2h --metric cpu
    """
    client = client_from_ctx(ctx)
    cid, name, _host, _port = _resolve_cluster(client, cluster)
    collected = monitoring.collect_history(
        client, cid, list(metrics) or list(monitoring.DB_OVERVIEW),
        monitoring.parse_window(since),
    )
    if as_json:
        click.echo(monitoring.history_json(name, cid, since, collected))
        return
    monitoring.render_history(name, cid, since, collected)


# DigitalOcean Managed PostgreSQL list prices (USD/month, single node). DO does not expose
# these via the API, so this is a curated reference — the resize page always shows the exact
# amount before you confirm. Basic (db-s) line + a couple of general-purpose (gd) tiers.
_DB_MONTHLY_USD = {
    "db-s-1vcpu-1gb": 15, "db-s-1vcpu-2gb": 15, "db-s-2vcpu-4gb": 30,
    "db-s-4vcpu-8gb": 60, "db-s-6vcpu-16gb": 120,
    "db-amd-1vcpu-2gb": 18, "db-amd-2vcpu-4gb": 36, "db-amd-4vcpu-8gb": 72,
    "db-intel-1vcpu-2gb": 18, "db-intel-2vcpu-4gb": 36, "db-intel-4vcpu-8gb": 72,
    "gd-2vcpu-8gb": 75, "gd-4vcpu-16gb": 150,
}

import re as _re
def _spec(slug):
    """(vcpu, gb) parsed from a size slug, or (None, None)."""
    m = _re.search(r"(\d+)vcpu-(\d+)gb", slug)
    return (int(m.group(1)), int(m.group(2))) if m else (None, None)


@databases_group.command("plans")
@click.argument("cluster")
@click.option("--all", "show_all", is_flag=True, help="Show every available size, not just upgrades.")
@click.pass_context
def cluster_plans(ctx, cluster, show_all):
    """List resize options (size, vCPU, RAM) + DO list price for a managed DB.

    Marks the CURRENT plan and, by default, only sizes >= current vCPU (upgrades).
    Prices are DO's published monthly rates — the resize page shows the exact charge.

        operationsdo do databases plans pgcluster1
    """
    client = client_from_ctx(ctx)
    cid, name, host, port = _resolve_cluster(client, cluster)
    db = client.get(f"/databases/{cid}").get("database", {})
    cur = db.get("size"); nodes = db.get("num_nodes", 1); engine = db.get("engine", "pg")
    cur_vcpu, _ = _spec(cur)
    opts = client.get("/databases/options").get("options", {}) or {}
    layouts = (opts.get(engine, {}) or {}).get("layouts", [])
    sizes = []
    for L in layouts:
        if L.get("num_nodes") == nodes:
            sizes.extend(L.get("sizes", []))
    sizes = sorted(set(sizes), key=lambda s: (_spec(s)[0] or 0, _spec(s)[1] or 0))
    cur_price = _DB_MONTHLY_USD.get(cur)
    click.echo(f"{name}  engine={engine} nodes={nodes}")
    click.echo(f"current: {cur}  ({cur_vcpu or '?'} vCPU / {_spec(cur)[1] or '?'} GB)"
               + (f"  ~${cur_price}/mo" if cur_price else ""))
    click.echo("")
    click.echo(f"{'SIZE':22s}  {'vCPU':>4s}  {'RAM':>6s}  {'~$/mo':>7s}  {'Δ/mo':>7s}")
    for s in sizes:
        v, g = _spec(s)
        if not show_all and (v is None or (cur_vcpu and v < cur_vcpu)):
            continue
        price = _DB_MONTHLY_USD.get(s)
        pstr = f"${price}" if price is not None else "—"
        dstr = (f"+${price-cur_price}" if (price is not None and cur_price is not None) else "—")
        mark = "  <-- current" if s == cur else ""
        click.echo(f"{s:22s}  {str(v or '?'):>4s}  {str(g or '?')+'GB':>6s}  {pstr:>7s}  {dstr:>7s}{mark}")
    click.echo("")
    click.echo("Prices are DO published monthly rates (— = not in table; confirm on the resize page).")
    click.echo(f"Resize with: operationsdo do databases resize {name} <size>   (or DO console)")


@databases_group.command("resize")
@click.argument("cluster")
@click.argument("size")
@click.option("--nodes", type=int, default=None, help="Node count (default: keep current).")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def cluster_resize(ctx, cluster, size, nodes, yes):
    """Resize a managed DB cluster to SIZE (a slug from `operationsdo do databases plans`).

    Scaling UP is online with a short failover (seconds of write interruption).
    Storage/RAM can grow but NOT shrink below current usage. Confirm the price on
    the DO console — DO does not return it via API.

        operationsdo do databases resize pgcluster1 db-s-2vcpu-4gb
    """
    client = client_from_ctx(ctx)
    cid, name, host, port = _resolve_cluster(client, cluster)
    db = client.get(f"/databases/{cid}").get("database", {})
    cur = db.get("size"); cur_nodes = db.get("num_nodes", 1)
    tgt_nodes = nodes if nodes is not None else cur_nodes
    if size == cur and tgt_nodes == cur_nodes:
        click.echo(f"{name} is already {cur} x{cur_nodes}. Nothing to do.")
        return
    price = _DB_MONTHLY_USD.get(size)
    click.echo(f"{name}: {cur} x{cur_nodes}  ->  {size} x{tgt_nodes}"
               + (f"   (~${price}/mo)" if price else ""))
    click.echo("Scaling up is online with a brief failover (a few seconds of write interruption).")
    if ctx.obj.get("dry_run"):
        click.echo(f"[dry-run] would PUT /databases/{cid}/resize size={size} num_nodes={tgt_nodes}")
        return
    if not yes:
        click.confirm(f"Resize {name} to {size} x{tgt_nodes} now?", abort=True)
    client.put(f"/databases/{cid}/resize", {"size": size, "num_nodes": tgt_nodes})
    click.echo("Resize started. Track status with: operationsdo do databases list  (status -> 'resizing' -> 'online')")
    click.echo("Re-check load after it finishes: operationsdo do databases metrics " + name)


# ── connection pools ────────────────────────────────────────────────────────────
#
# A managed cluster has a hard `max_connections` (50 on the smaller Postgres plans, minus 3
# reserved for superusers). Every app process holding a SQLAlchemy pool takes a slice of that,
# and the limit is CLUSTER-wide — so one app opening too many connections does not degrade
# itself, it locks every other database on the cluster out with:
#
#     FATAL: remaining connection slots are reserved for roles with the SUPERUSER attribute
#
# A connection pool (PgBouncer, run by DigitalOcean) fixes that by multiplexing: clients connect
# to the pool, and in `transaction` mode a server connection is held only for the length of a
# transaction. So a pool of 12 can serve far more than 12 idle app connections.
#
# The pool RESERVES its size from the same cluster limit, so it is a reallocation, not free
# capacity — `operationsdo do databases pools` prints the arithmetic so you can see what is left for everyone else.

#: DigitalOcean pool modes. `transaction` is the one that actually saves connections; it also
#: forbids session state (LISTEN/NOTIFY, advisory locks, server-side cursors, session SET,
#: temp tables), so check the app before choosing it. `session` is a straight proxy and saves
#: nothing. `statement` additionally forbids multi-statement transactions.
POOL_MODES = ("transaction", "session", "statement")


@databases_group.command("pools")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API objects.")
@click.pass_context
def list_pools(ctx, cluster, as_json):
    """List a cluster's connection pools, and what they leave for everything else.

    CLUSTER is an id or name (see `operationsdo do databases list`).

        operationsdo do databases pools pgcluster1
    """
    client = client_from_ctx(ctx)
    cluster_id, name, _host, _port = _resolve_cluster(client, cluster)
    pools = client.get(f"/databases/{cluster_id}/pools").get("pools") or []
    if as_json:
        click.echo(json.dumps(pools, indent=2))
        return
    click.echo(f"{name}  ({cluster_id})")
    if not pools:
        click.echo("\n  No connection pools. Every client connects directly, so each app "
                   "process\n  holds its own slice of the cluster's connection limit.")
        return
    click.echo(f"\n  {'NAME':24s}  {'DB':18s}  {'USER':14s}  {'MODE':12s}  SIZE")
    for pool in pools:
        conn = pool.get("connection") or {}
        click.echo(
            f"  {pool.get('name', '?'):24s}  {pool.get('db', '?'):18s}  "
            f"{pool.get('user', '?') or '-':14s}  {pool.get('mode', '?'):12s}  "
            f"{pool.get('size', '?')}"
        )
        if conn.get("host"):
            click.echo(f"      {conn.get('host')}:{conn.get('port')}/{conn.get('database')}")
    reserved = sum(int(p.get("size") or 0) for p in pools)
    click.echo(f"\n  {reserved} connection(s) reserved by pools.")
    click.echo("  Pools reserve from the cluster limit — they reallocate capacity, not add it.")


@databases_group.command("pool-create")
@click.argument("cluster")
@click.option("--name", "pool_name", required=True, help="Name for the pool (becomes the database name in the connection URI).")
@click.option("--db", "db_name", required=True, help="Database the pool fronts.")
@click.option("--user", "db_user", required=True, help="Database user the pool connects as.")
@click.option("--size", type=int, required=True, help="Server connections the pool reserves from the cluster limit.")
@click.option("--mode", type=click.Choice(POOL_MODES), default="transaction", show_default=True)
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API object.")
@click.pass_context
def create_pool(ctx, cluster, pool_name, db_name, db_user, size, mode, as_json):
    """Create a connection pool in front of one database.

        operationsdo do databases pool-create pgcluster1 --name leadsprod-pool \
            --db leadsprod --user adsapp --size 12

    The URI it returns differs from the direct one in two ways that catch people out: a
    different PORT, and the POOL NAME in place of the database name. Point the app at it — but
    keep migrations and any tool that reads `pg_stat_activity` on the DIRECT URI, because DDL
    wants a real session and through a pooler that view shows the pooler's own connections.
    """
    client = client_from_ctx(ctx)
    cluster_id, name, _host, _port = _resolve_cluster(client, cluster)
    body = {"name": pool_name, "mode": mode, "size": int(size), "db": db_name, "user": db_user}
    pool = (client.post(f"/databases/{cluster_id}/pools", body) or {}).get("pool") or {}
    if as_json:
        click.echo(json.dumps(pool, indent=2))
        return
    conn = pool.get("connection") or {}
    click.echo(f"Created pool {pool_name!r} on {name} — {mode} mode, size {size}.")
    if conn.get("uri"):
        click.echo(f"\n  {conn['uri']}\n")
    click.echo("  Point the app's DATABASE URI at that. Keep alembic and pg_stat_activity "
               "tools\n  on the direct URI.")


@databases_group.command("pool-delete")
@click.argument("cluster")
@click.argument("pool_name")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def delete_pool(ctx, cluster, pool_name, yes):
    """Delete a connection pool.

    Anything still pointed at the pool's URI stops connecting the moment this runs, so repoint
    the apps first.
    """
    client = client_from_ctx(ctx)
    cluster_id, name, _host, _port = _resolve_cluster(client, cluster)
    if not yes:
        click.confirm(
            f"Delete pool {pool_name!r} from {name}? Anything using its URI will fail.",
            abort=True,
        )
    client.delete(f"/databases/{cluster_id}/pools/{pool_name}")
    click.echo(f"Deleted pool {pool_name!r} from {name}.")


#: DigitalOcean sets managed-Postgres ``max_connections`` to 25 per GB of RAM, and reserves 3
#: of those for superusers. There is no API field and no exporter metric for it, so it is
#: derived from the plan slug — verified against pgcluster1 (db-s-1vcpu-2gb -> 25*2 = 50, which
#: is exactly what `SHOW max_connections` returns).
_CONNECTIONS_PER_GB = 25
_SUPERUSER_RESERVED = 3


def _connection_limit(size_slug: str, num_nodes: int = 1):
    """Usable connections for a plan slug, or None if the RAM cannot be read from it."""
    match = re.search(r"(\d+)gb", size_slug or "", re.IGNORECASE)
    if not match:
        return None, None
    total = int(match.group(1)) * _CONNECTIONS_PER_GB
    return total, total - _SUPERUSER_RESERVED


@databases_group.command("connections")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit parsed values as JSON.")
@click.pass_context
def cluster_connections(ctx, cluster, as_json):
    """How many connections the cluster is using, and how close to the limit that is.

    Connection exhaustion is a CLUSTER-wide failure with an app-specific-looking error — every
    database starts refusing with "remaining connection slots are reserved for roles with the
    SUPERUSER attribute", naming none of the apps responsible. So the useful number is not "is
    my app fine" but "how much of the shared limit is left, and who is holding it".

    Reads the same DBaaS Prometheus endpoint as `operationsdo do databases metrics`, so it needs no database
    credentials.

        operationsdo do databases connections pgcluster1
    """
    client = client_from_ctx(ctx)
    clusters = client.paginate("/databases", "databases")
    match = next((c for c in clusters if c.get("id") == cluster or c.get("name") == cluster), None)
    if not match:
        raise click.ClickException(f"No managed database matching {cluster!r} (try `operationsdo do databases list`).")
    cluster_id, name = match["id"], match.get("name")
    host = (match.get("connection") or {}).get("host")
    if not host:
        raise click.ClickException(f"Cluster {name} has no connection host.")
    # DigitalOcean's postgres collector publishes the pg_stat_activity family on a slower cycle
    # than the scrape, so a given scrape often carries none of it — observed returning 21 label
    # sets and then nothing seconds later. Retry a couple of times before believing the absence,
    # because the alternative (reporting zero connections) is worse than reporting nothing.
    metrics = {}
    for attempt in range(3):
        metrics = _scrape_dbaas_prometheus(client, host)
        if metrics.get("postgresql_pg_stat_activity_conn_count"):
            break
        if attempt < 2:
            time.sleep(2)

    def _by_database(metric_name):
        out = {}
        for labels, value in (metrics.get(metric_name) or {}).items():
            found = re.search(r'datname="([^"]+)"', labels)
            if found and value:
                out[found.group(1)] = out.get(found.group(1), 0.0) + value
        return out

    total_by_db = _by_database("postgresql_pg_stat_activity_conn_count")
    active_by_db = _by_database("postgresql_pg_stat_activity_active_conn_count")
    idle_by_db = _by_database("postgresql_pg_stat_activity_idle_conn_count")
    have_metrics = bool(total_by_db)
    in_use = int(sum(total_by_db.values())) if have_metrics else None
    hard_limit, usable = _connection_limit(match.get("size", ""), match.get("num_nodes") or 1)

    if as_json:
        click.echo(json.dumps({
            "cluster": name, "id": cluster_id, "size": match.get("size"),
            "max_connections": hard_limit, "usable": usable,
            "in_use_by_databases": in_use, "metrics_available": have_metrics,
            "per_database": {d: {"total": int(v), "active": int(active_by_db.get(d, 0)),
                                 "idle": int(idle_by_db.get(d, 0))}
                             for d, v in total_by_db.items()},
        }, indent=2))
        return

    click.echo(f"{name}  ({cluster_id})   {match.get('size')}")
    if hard_limit:
        click.echo(f"  max_connections   {hard_limit}   ({usable} usable, "
                   f"{_SUPERUSER_RESERVED} reserved for superusers)")
    if not have_metrics:
        # Deliberately no usage figure here. Printing "0 in use" from a scrape that simply did
        # not carry the metric reads as "plenty of headroom" at exactly the moment someone is
        # checking whether they have run out.
        click.echo("\n  Connection metrics were not in this scrape (DigitalOcean publishes the\n"
                   "  pg_stat_activity family on a slower cycle). Retried 3x — try again shortly.")
        return

    click.echo(f"  used by databases {in_use}"
               + (f"   — {usable - in_use} free" if usable else ""))
    # Postgres' own background workers also hold slots, so the databases never account for the
    # whole limit; the gap is normal and is why this reports both numbers rather than one.
    if usable and in_use / usable >= 0.9:
        click.echo("\n  ** over 90% of the usable limit — other databases on this cluster will\n"
                   "     start failing to connect. Consider `operationsdo do databases pool-create`. **")

    click.echo(f"\n  {'DATABASE':22s} {'TOTAL':>6} {'ACTIVE':>7} {'IDLE':>6}")
    for db_name, value in sorted(total_by_db.items(), key=lambda kv: -kv[1]):
        click.echo(f"  {db_name:22s} {int(value):>6} {int(active_by_db.get(db_name, 0)):>7} "
                   f"{int(idle_by_db.get(db_name, 0)):>6}")


# ── database users ──────────────────────────────────────────────────────────────
#
# Creating the user is the easy half. DigitalOcean's API makes a login role with no rights to
# anything, and the three ways that then fails are not interchangeable:
#
#   permission denied for table X    -> no DML grant           (GRANT fixes it)
#   permission denied for schema     -> no CREATE on schema    (GRANT fixes it)
#   must be owner of table X         -> not the OWNER          (GRANT does NOT fix it)
#
# The third is the one that wastes an afternoon: `GRANT ALL PRIVILEGES` does not let you run
# ALTER TABLE, because ALTER requires ownership, not privileges. Alembic needs all three, so a
# user created for migrations must be made a MEMBER of whichever role owns the tables.
#
# And the ordering is load-bearing. `ALTER TABLE ... OWNER TO r` requires that the role running
# it is already a member of r AND that r already has CREATE on the schema; do it in the other
# order and every single ALTER fails with "permission denied for schema public".

def _grant_sql(user: str, db: str, owner_role: str, reassign: bool) -> list[str]:
    """The statements that give ``user`` migration rights, in an order that works."""
    if not reassign:
        # Tables already belong to a role we can just join (the common case: an app user that
        # created the schema). Membership carries ownership of everything it owns now and later.
        return [
            f'GRANT "{owner_role}" TO "{user}"',
            f'GRANT USAGE, CREATE ON SCHEMA public TO "{owner_role}"',
            f'GRANT ALL PRIVILEGES ON DATABASE "{db}" TO "{user}"',
        ]
    # Tables belong to the cluster admin. Joining THAT would hand the app CREATEROLE/CREATEDB over
    # the whole cluster, so move ownership to a NOLOGIN group role instead and give it to both.
    return [
        f'CREATE ROLE "{owner_role}" NOLOGIN',
        f'GRANT USAGE, CREATE ON SCHEMA public TO "{owner_role}"',
        f'GRANT "{owner_role}" TO CURRENT_USER',
        "-- then, for every table: ALTER TABLE public.<t> OWNER TO " + owner_role,
        f'GRANT "{owner_role}" TO "{user}"',
        f'GRANT ALL PRIVILEGES ON DATABASE "{db}" TO "{user}"',
    ]


@databases_group.command("users")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API objects.")
@click.pass_context
def list_users(ctx, cluster, as_json):
    """List a cluster's database users."""
    client = client_from_ctx(ctx)
    cluster_id, name, _host, _port = _resolve_cluster(client, cluster)
    users = client.get(f"/databases/{cluster_id}/users").get("users") or []
    if as_json:
        click.echo(json.dumps(users, indent=2))
        return
    click.echo(f"{name}  ({cluster_id})\n")
    click.echo(f"  {'NAME':28s}  ROLE")
    for user in sorted(users, key=lambda u: u.get("name", "")):
        click.echo(f"  {user.get('name', '?'):28s}  {user.get('role', '?')}")


@databases_group.command("user-create")
@click.argument("cluster")
@click.option("--name", "user_name", required=True, help="Login role to create.")
@click.option("--db", "db_name", required=True, help="Database the user will migrate.")
@click.option("--owner-role", required=True,
              help="Role that owns (or will own) the tables. The new user is made a member of it.")
@click.option("--reassign", is_flag=True,
              help="Tables belong to the cluster admin: create OWNER-ROLE as a NOLOGIN group and "
                   "move ownership to it, instead of joining the admin role.")
@click.option("--show-password", is_flag=True, help="Print the generated password.")
@click.pass_context
def create_user(ctx, cluster, user_name, db_name, owner_role, reassign, show_password):
    """Create a database user and print the grants it needs to run migrations.

        operationsdo do databases user-create pgcluster1 --name adsapp_core \
            --db leadsprod --owner-role adsapp

    Creates the login role through the DigitalOcean API, then prints the SQL to run as the
    cluster admin. The SQL is printed rather than executed because granting rights on a live
    database is not something a CLI should do behind your back — and because the ordering
    matters enough to be worth reading before it runs.
    """
    client = client_from_ctx(ctx)
    cluster_id, name, _host, _port = _resolve_cluster(client, cluster)
    existing = {u.get("name") for u in (client.get(f"/databases/{cluster_id}/users").get("users") or [])}
    if user_name in existing:
        click.echo(f"User {user_name!r} already exists on {name}.")
    else:
        created = (client.post(f"/databases/{cluster_id}/users", {"name": user_name}) or {}).get("user") or {}
        click.echo(f"Created user {user_name!r} on {name} (role={created.get('role', '?')}).")
        if show_password and created.get("password"):
            click.echo(f"  password: {created['password']}")
        else:
            click.echo("  password: (re-run with --show-password, or read it from the DO panel)")

    click.echo("\nRun these as the cluster admin, in this order:\n")
    for statement in _grant_sql(user_name, db_name, owner_role, reassign):
        click.echo(f"  {statement};" if not statement.startswith("--") else f"  {statement}")
    click.echo("\nOrder matters: ALTER TABLE ... OWNER TO needs the executing role to already be\n"
               "a member of the owner role AND that role to already hold CREATE on the schema.\n"
               "Reversed, every ALTER fails with \"permission denied for schema public\".")


# Registered here rather than in its own group: it answers a `db` question (who is using the
# pool) even though it reaches the answer over SSH rather than through the DigitalOcean API.
from operations.commands.pool_audit import pool_audit  # noqa: E402

databases_group.add_command(pool_audit)

# Local dump/verify. Same `db` noun, but these run pg_dump on the machine you are
# sitting at rather than calling the DigitalOcean API — a backup that only exists
# inside the account it is backing up is not a backup.
from operations.commands.db_backup import (  # noqa: E402
    backup_command,
    backups_command,
    restore_check_command,
)

databases_group.add_command(backup_command)
databases_group.add_command(backups_command)
databases_group.add_command(restore_check_command)


# ── databases inside a cluster ──────────────────────────────────────────────────
#
# `operationsdo do databases list` answers "which CLUSTERS exist"; these answer "which DATABASES live
# inside one, and what URI does an app use to reach a given one".
#
# That second question is the one that kept sending people to the DigitalOcean web
# console. The console shows a connection string for the cluster's DEFAULT database
# (`defaultdb`) as the default user (`doadmin`) — which is exactly the URI an app
# must NOT use. Handing an app doadmin is handing it the whole cluster, and every
# other database on it. So `operationsdo do databases uri` builds the string from parts instead: the
# cluster's host/port/CA from the API, the database and user YOU name, and a
# password that is never guessed (see below).

def _cluster_obj(client, ref: str) -> dict:
    """Return the full cluster object for a name or id."""
    clusters = client.paginate("/databases", "databases")
    match = next((c for c in clusters if c.get("id") == ref or c.get("name") == ref), None)
    if not match:
        raise click.ClickException(f"No managed database matching {ref!r} (try `operationsdo do databases list`).")
    return match


@databases_group.command("databases")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API objects.")
@click.pass_context
def list_cluster_databases(ctx, cluster, as_json):
    """List the databases inside one cluster.

        operationsdo do databases dbs pgcluster1

    A managed cluster is a host, not a database — several apps share one, each with
    its own database and its own login role. This is the inventory of that sharing,
    and the thing to check before `db-create` so a name is not taken twice.
    """
    client = client_from_ctx(ctx)
    obj = _cluster_obj(client, cluster)
    cluster_id, name = obj["id"], obj.get("name")
    dbs = client.get(f"/databases/{cluster_id}/dbs").get("dbs") or []
    if as_json:
        click.echo(json.dumps(dbs, indent=2))
        return
    click.echo(f"{name}  ({cluster_id})   {obj.get('engine')}  {obj.get('size')}\n")
    for db in sorted(dbs, key=lambda d: d.get("name", "")):
        click.echo(f"  {db.get('name')}")
    click.echo(f"\n{len(dbs)} database(s). `operationsdo do databases connections {name}` for who is using the slots.")


@databases_group.command("db-create")
@click.argument("cluster")
@click.argument("db_name")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API object.")
@click.pass_context
def create_database(ctx, cluster, db_name, as_json):
    """Create a database inside an existing cluster.

        operationsdo do databases db-create pgcluster1 serveappprod

    Idempotent: a database that already exists is reported, not recreated.

    This adds no cost — a managed cluster bills per NODE, and databases inside it are
    free. What it does consume is CONNECTIONS, which are a fixed cluster-wide budget
    (25 per GB of RAM, minus 3 for superusers). So a new database on a busy cluster is
    the cheap half of a decision whose expensive half is `operationsdo do databases connections`.
    """
    client = client_from_ctx(ctx)
    obj = _cluster_obj(client, cluster)
    cluster_id, name = obj["id"], obj.get("name")
    existing = {d.get("name") for d in (client.get(f"/databases/{cluster_id}/dbs").get("dbs") or [])}
    if db_name in existing:
        click.echo(f"Database {db_name!r} already exists on {name}.")
        return
    created = (client.post(f"/databases/{cluster_id}/dbs", {"name": db_name}) or {}).get("db") or {}
    if as_json:
        click.echo(json.dumps(created, indent=2))
        return
    click.echo(f"Created database {db_name!r} on {name}.")
    click.echo(f"\n  Next: operationsdo do databases user-create {name} --name <role> --db {db_name} --owner-role <role>")
    click.echo(f"        operationsdo do databases uri {name} --db {db_name} --user <role> --password <pw>")


@databases_group.command("uri")
@click.argument("cluster")
@click.option("--db", "db_name", required=True, help="Database to connect to.")
@click.option("--user", "db_user", required=True, help="Login role to connect as.")
@click.option("--password", default=None,
              help="The role's password. Omitted: a {PASSWORD} placeholder is left in the URI.")
@click.option("--pool", "pool_name", default=None,
              help="Build the URI for this connection POOL instead of a direct connection.")
@click.option("--sslmode", default="require", show_default=True)
@click.pass_context
def database_uri(ctx, cluster, db_name, db_user, password, pool_name, sslmode):
    """Print the connection URI an app should use for one database.

        operationsdo do databases uri pgcluster1 --db serveappprod --user serveapp --password "$PW"

    Built from parts rather than copied from the DigitalOcean console, because the
    console hands you the DEFAULT database as the DEFAULT user — `defaultdb` as
    `doadmin` — and doadmin is the cluster admin. An app given that URI can read and
    drop every OTHER app's database on the same cluster. This command cannot produce
    that by accident: it makes you name the database and the role.

    The password is never fetched. DigitalOcean returns a user's password on the API
    object, so this COULD read it — but then every shell history and CI log that ran
    `operationsdo do databases uri` would carry a live credential. Pass it in (from the rc, a secret
    store, or `user-create --show-password`) or get the placeholder and fill it where
    the secret already lives.
    """
    client = client_from_ctx(ctx)
    obj = _cluster_obj(client, cluster)
    conn = obj.get("connection") or {}
    host, port = conn.get("host"), conn.get("port")

    if pool_name:
        pools = (client.get(f"/databases/{obj['id']}/pools").get("pools") or [])
        pool = next((p for p in pools if p.get("name") == pool_name), None)
        if not pool:
            raise click.ClickException(
                f"No pool named {pool_name!r} on {obj.get('name')} (try `operationsdo do databases pools {obj.get('name')}`)."
            )
        pconn = pool.get("connection") or {}
        host, port = pconn.get("host", host), pconn.get("port", port)
        # A pool's URI carries the POOL NAME where the database name normally goes.
        db_name = pool_name

    if not host or not port:
        raise click.ClickException(f"Cluster {obj.get('name')} exposes no connection host/port.")

    secret = password if password else "{PASSWORD}"
    scheme = "postgresql" if obj.get("engine") == "pg" else obj.get("engine", "postgresql")
    uri = f"{scheme}://{db_user}:{secret}@{host}:{port}/{db_name}?sslmode={sslmode}"
    click.echo(uri)
    if not password:
        click.secho("\n  {PASSWORD} is a placeholder — substitute the role's real password.",
                    err=True, fg="yellow")


@databases_group.command("grant-owner")
@click.argument("cluster")
@click.option("--db", "db_name", required=True, help="Database to hand over.")
@click.option("--user", "db_user", required=True, help="Login role that should own it.")
@click.option("--execute", is_flag=True,
              help="Actually run the statements as the cluster admin. Without it, they are printed.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt when executing.")
@click.pass_context
def grant_owner(ctx, cluster, db_name, db_user, execute, yes):
    """Make a role the OWNER of a freshly created database, so migrations can run.

        operationsdo do databases db-create pgcluster1 serveappprod
        operationsdo do databases user-create pgcluster1 --name serveapp --db serveappprod --owner-role serveapp
        operationsdo do databases grant-owner pgcluster1 --db serveappprod --user serveapp --execute

    The step between "the API created my database and my user" and "alembic works", and
    the reason that gap exists is a Postgres 15 change: ``public`` no longer grants CREATE
    to PUBLIC. So on PG >= 15 a brand-new role connects successfully and then fails the
    first ``CREATE TABLE`` with *permission denied for schema public* — which reads like a
    bad password or a firewall, and is neither.

    ``user-create`` prints grants for the other case: an EXISTING database whose tables
    already belong to some role the new user can join. On an EMPTY database there is no
    such role and nothing to join; ownership has to be handed over instead. That is all
    this does, and only safely for a database that is empty or already the user's — moving
    ownership of a database another app is using would break that app's role assumptions.

    Executing needs the cluster admin, whose password comes from the DigitalOcean API, and
    a local ``psql``. Without ``--execute`` the SQL is printed for you to run yourself.
    """
    client = client_from_ctx(ctx)
    obj = _cluster_obj(client, cluster)
    cluster_id, name = obj["id"], obj.get("name")

    statements = [
        f'GRANT ALL PRIVILEGES ON DATABASE "{db_name}" TO "{db_user}"',
        f'GRANT USAGE, CREATE ON SCHEMA public TO "{db_user}"',
        f'ALTER SCHEMA public OWNER TO "{db_user}"',
        f'ALTER DATABASE "{db_name}" OWNER TO "{db_user}"',
    ]

    if not execute:
        click.echo(f"Run these on {name}/{db_name} as the cluster admin:\n")
        for statement in statements:
            click.echo(f"  {statement};")
        click.echo("\nRe-run with --execute to have operationsdo run them for you.")
        return

    if not yes:
        click.confirm(
            f"Make {db_user!r} the owner of {db_name!r} on {name}? "
            f"Only do this for a database that is empty or already theirs.",
            abort=True,
        )

    users = client.get(f"/databases/{cluster_id}/users").get("users") or []
    admin = next((u for u in users if u.get("role") == "primary"), None)
    if not admin or not admin.get("password"):
        raise click.ClickException(
            f"Could not read the cluster admin's password for {name} from the DigitalOcean API."
        )
    conn = obj.get("connection") or {}
    from operations.commands.db_backup import require_pg_tool  # local import: optional dependency

    psql = require_pg_tool("psql")
    # Password via PGPASSWORD, never in argv — the URI would otherwise show in `ps` output.
    import os as _os
    import subprocess as _sp

    env = dict(_os.environ, PGPASSWORD=admin["password"])
    uri = (f"postgresql://{admin['name']}@{conn.get('host')}:{conn.get('port')}"
           f"/{db_name}?sslmode=require")
    args = [psql, "--dbname", uri, "-v", "ON_ERROR_STOP=1"]
    for statement in statements:
        args += ["-c", statement]
    proc = _sp.run(args, env=env, capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        raise click.ClickException(f"psql failed:\n{proc.stderr.strip()}")
    click.echo(proc.stdout.strip())
    click.secho(f"\n{db_user!r} now owns {db_name!r} on {name} — migrations can run.", fg="green")

@databases_group.command("load")
@click.argument("dump_path", type=click.Path(exists=True, dir_okay=False))
@click.option("--container", required=True, help="Container running the database on the droplet.")
@click.option("--database", required=True, help="Database name to load into.")
@click.option("--engine", default="mysql", show_default=True,
              type=click.Choice(["mysql", "postgres"]),
              help="mysql covers MariaDB.")
@click.option("--strip-definer/--keep-definer", default=True, show_default=True,
              help="Remove DEFINER clauses (MySQL): the dump's role does not exist on the "
                   "droplet and every trigger would fail to load.")
@click.option("--yes", is_flag=True, help="Load even though the target is not empty.")
@click.pass_context
def db_load(ctx, dump_path, container, database, engine, strip_definer, yes):
    """Load a SQL dump into a database CONTAINER on the droplet.

        operationsdo -c <rc> -t production db load backups/.../database.sql.gz \\
            --container qctms2_mariadb --database qctms2

    The counterpart `operationsdo do databases backup` never had: that one is pg_dump-only and assumes a
    managed cluster. Credentials come from the running container's own environment.
    """
    from operations.commands import db_load as impl
    from operations.cli import _open_ssh, find_config
    from operations.config import load_config, validate

    path = find_config(ctx.obj.get("config_path"), ctx.obj.get("target", "production"))
    config = load_config(path, ctx.obj.get("target", "production"))
    validate(config, impl.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        impl.run(ssh, config, dump_path, container, database, engine,
                 strip_definer, yes, dry_run=ctx.obj["dry_run"])
