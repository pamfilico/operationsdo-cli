"""Managed database commands — every one through operations.do, none with a DigitalOcean token.

    operationsdo do databases list                              the clusters (name, id, engine, status)
    operationsdo do databases health pgcluster1                 status, CPU/memory/disk/load, connections, alerts
    operationsdo do databases alerts pgcluster1                 our rules, DigitalOcean's rules, problems
    operationsdo do databases alerts add pgcluster1 --metric cpu --above 80 --for 10m
    operationsdo do databases resize pgcluster1 db-s-2vcpu-4gb  type the cluster's name to confirm
    operationsdo do databases user-create pgcluster1 --name app_user --db app
    operationsdo do databases uri pgcluster1 --db app --user app_user --show-password

Why operations.do
-----------------
operations.do holds the account's DigitalOcean token, runs the checks, keeps the history and records who
did what. The rc holds only its own ``OPERATIONS_API_KEY`` (scopes ``databases:read``,
``databases:write``, and ``databases:secrets`` for a password). There is no fallback to a local token:
with no key the command stops and says so.

A CLUSTER argument is a name or an id; it is resolved through ``GET /do/databases``.

Typed confirms
--------------
Every change to the cluster itself (resize, pools, settings, trusted sources, users, password rotation,
DigitalOcean's alert rules) asks you to type the cluster's name; ``--yes`` sends the name itself. The
shared production cluster is no exception. Changes to operations.do's own rules and the watch change
nothing on the cluster and ask nothing.

Passwords
---------
No read returns one. ``user-create`` and ``user-rotate`` write the new password to ``./<user>.password``
(mode 0600) and never print it. ``uri --show-password`` asks operations.do for one user's password, which
it records; ``doadmin`` needs ``--confirm doadmin``.

Trusted sources
---------------
A cluster's trusted sources are the quietest way to break a migration: move an app onto a droplet and,
if the cluster has any rules at all, the droplet is refused with a timeout that looks like a network
problem. An EMPTY list means no source restriction (reachable with the password over TLS); adding the
first rule switches the cluster to allow-list mode. ``allow-droplet`` / ``deny-droplet`` read the
whole list, change one entry and write it back — the write replaces the list.
"""

from __future__ import annotations

import functools
import json
import os
import re

import click
from operationsdo_sdk import OperationsdoApiClient, OperationsError

from operations import monitoring
from operations.ops_api import api_base

#: Rule kinds DigitalOcean accepts in a database firewall ("trusted sources").
RULE_TYPES = ("droplet", "k8s", "ip_addr", "tag", "app")

#: What the commands say when the rc has no operations.do key.
MISSING_KEY = "needs operations.do: add OPERATIONS_API_KEY to the rc"

POSTGRES_ENGINES = ("pg", "postgres", "postgresql")


# ── operations.do ───────────────────────────────────────────────────────────────


def _ops(ctx) -> OperationsdoApiClient:
    """The SDK for the rc's operations.do key. The one seam the tests replace.

    The rc's ``OPERATIONS_API_KEY`` first; with none, the short-lived key ``operationsdo admin token --
    operationsdo do databases …`` hands over in ``OPERATIONS_ADMIN_TOKEN``. Never a DigitalOcean token.
    One attempt per call: a command that POSTs must not repeat it.
    """
    config = (ctx.obj or {}).get("config") or {}
    key = ((config.get("OPERATIONS_API_KEY") or "").strip()
           or (os.environ.get("OPERATIONS_ADMIN_TOKEN") or "").strip())
    if not key:
        raise click.ClickException(f"`do databases` {MISSING_KEY} (no DigitalOcean token is used).")
    return OperationsdoApiClient(api_base(config).removesuffix("/api/v1"), key, timeout=90, retries=1)


def _ops_errors(fn):
    """Turn the SDK's errors into the CLI's: operations.do's own message, and the scope when it is one."""

    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        try:
            return fn(*args, **kwargs)
        except OperationsError as exc:
            raise click.ClickException(_error_text(exc)) from None

    return wrapper


def _error_text(exc: OperationsError) -> str:
    if exc.status_code is None:
        return f"Could not reach operations.do: {exc.message}"
    text = f"operations.do ({exc.status_code}): {exc.message}"
    if exc.status_code in (401, 403):
        text += (" — the rc's OPERATIONS_API_KEY needs databases:read (reads), databases:write "
                 "(changes) or databases:secrets (a password).")
    return text


def _command(name, **kwargs):
    """``@databases_group.command(name)`` + the context + SDK errors as ``ClickException``."""

    def decorator(fn):
        return databases_group.command(name, **kwargs)(click.pass_context(_ops_errors(fn)))

    return decorator


def _cluster(dbs, ref: str) -> dict:
    """The cluster ``ref`` names (id first, then name), from operations.do's list."""
    clusters = dbs.list() or []
    if isinstance(clusters, dict):
        clusters = clusters.get("databases") or []
    match = ([c for c in clusters if c.get("id") == ref]
             or [c for c in clusters if c.get("name") == ref])
    if not match:
        raise click.ClickException(
            f"No managed database matching {ref!r} (try `operationsdo do databases list`).")
    if len(match) > 1:
        ids = ", ".join(c.get("id", "?") for c in match)
        raise click.ClickException(f"Several clusters are named {ref!r} ({ids}); pass the id.")
    return match[0]


def _confirm_cluster(cluster: dict, yes: bool, what: str) -> str:
    """The cluster's name, typed by the user (or sent by ``--yes``): operations.do's ``confirm_name``."""
    name = cluster.get("name") or cluster.get("id")
    if yes:
        return name
    click.echo(what)
    typed = click.prompt(f"Type the cluster's name ({name}) to confirm", default="",
                         show_default=False)
    if typed.strip() != name:
        raise click.ClickException("The name did not match: nothing changed.")
    return name


def _write_secret(name: str, value: str, suffix: str = "password") -> str:
    """Write a secret to ``./<name>.<suffix>``, mode 0600, and return the path. Never printed."""
    safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", name) or "secret"
    path = os.path.abspath(f"{safe}.{suffix}")
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(value + "\n")
    os.chmod(path, 0o600)
    return path


def _region(cluster: dict) -> str:
    region = cluster.get("region")
    return (region.get("slug") or "?") if isinstance(region, dict) else (region or "?")


def _not_available(what: str):
    raise click.ClickException(f"not available through operations.do yet: {what}")


LEVEL_COLOUR = {"ok": "green", "warn": "yellow", "err": "red"}


def _level(level: str | None) -> str:
    return click.style(level or "?", fg=LEVEL_COLOUR.get(level or ""))


def _pct(value) -> str:
    return "     ?" if value is None else f"{value:5.1f}%"


@click.group("db")
@click.pass_context
def databases_group(ctx):
    """Managed databases through operations.do: health, alerts, size, pools, users, settings."""


# ── clusters ────────────────────────────────────────────────────────────────────


@_command("list")
@click.option("--json", "as_json", is_flag=True, help="Emit operations.do's objects.")
def list_databases(ctx, as_json):
    """List managed database clusters."""
    clusters = _ops(ctx).do.databases.list() or []
    if as_json:
        click.echo(json.dumps(clusters, indent=2))
        return
    if not clusters:
        click.echo("No managed databases on this account.")
        return
    click.echo(f"{'ID':38s}  {'NAME':24s}  {'ENGINE':8s}  {'REGION':8s}  STATUS")
    for cluster in clusters:
        click.echo(f"{cluster.get('id', '?'):38s}  {cluster.get('name', '?'):24s}  "
                   f"{cluster.get('engine', '?'):8s}  {_region(cluster):8s}  "
                   f"{cluster.get('status', '?')}")


# ── health, metrics, history, events ────────────────────────────────────────────

#: The health route's metrics, and the names `history` has always accepted for them.
HEALTH_METRICS = {"cpu": "cpu", "memory": "memory", "memory_utilization": "memory",
                  "disk": "disk", "disk_utilization": "disk", "load_15": "load_15"}
#: The health metric -> the monitoring module's name (its labels and percentage scale).
_MONITORING_NAME = {"cpu": "cpu", "memory": "memory_utilization", "disk": "disk_utilization",
                    "load_15": "load_15"}


def _range_for(seconds: int) -> str:
    return "1h" if seconds <= 3600 else "24h" if seconds <= 86400 else "7d"


@_command("health")
@click.argument("cluster")
@click.option("--range", "range_", type=click.Choice(["1h", "24h", "7d"]), default="24h",
              show_default=True, help="How far back the series reach.")
@click.option("--json", "as_json", is_flag=True, help="Emit operations.do's answer.")
def cluster_health(ctx, cluster, range_, as_json):
    """Is the cluster healthy: status, size, CPU/memory/disk/load now, connections, problems firing.

    Each number is coloured by the cluster's own alert rule when it has one, else 70 / 90 %.
    Exit code 1 while a problem is firing.

        operationsdo do databases health pgcluster1
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    health = dbs.health(target["id"], range_) or {}
    if as_json:
        click.echo(json.dumps(health, indent=2))
    else:
        _render_health(target, health)
    if health.get("firing"):
        ctx.exit(1)


def _render_health(target: dict, health: dict) -> None:
    c = health.get("cluster") or {}
    shared = click.style("  SHARED PRODUCTION", fg="red", bold=True) if c.get("shared") else ""
    click.echo(f"{c.get('name') or target.get('name')}  ({c.get('id') or target.get('id')}){shared}")
    price = f"  ${c['monthly_usd']}/mo" if c.get("monthly_usd") is not None else ""
    click.echo(f"  {c.get('engine', '?')} {c.get('version', '')}  {c.get('region', '?')}  "
               f"{c.get('size', '?')} x{c.get('num_nodes', '?')}{price}  status {c.get('status', '?')}")
    m = health.get("maintenance") or {}
    if m:
        pending = "  (maintenance pending)" if m.get("pending") else ""
        click.echo(f"  maintenance {m.get('day', '?')} {m.get('hour', '?')}{pending}")
    click.echo("")
    for key, label in (("cpu", "CPU"), ("memory", "Memory"), ("disk", "Disk"), ("load_15", "Load 15m")):
        metric = (health.get("metrics") or {}).get(key) or {}
        now = metric.get("now")
        value = (f"{now:6.2f} " if key == "load_15" else _pct(now)) if now is not None else "     ?"
        rule = metric.get("rule")
        rule_text = (f"   rule: above {rule.get('value')} for {rule.get('window_minutes')} min"
                     if rule else "")
        click.echo(f"  {label:10s} {value}  {_level(metric.get('level'))}{rule_text}")
    conn = health.get("connections")
    if conn:
        click.echo(f"  {'Connections':10s} {conn.get('now')} of {conn.get('limit')}  "
                   f"{_level(conn.get('level'))}")
    firing = health.get("firing") or 0
    click.echo("")
    if firing:
        click.secho(f"  {firing} problem(s) firing — operationsdo do databases alerts "
                    f"{c.get('name') or target.get('name')}", fg="red")
    else:
        click.echo("  no problems firing")
    watch = health.get("watch") or {}
    if watch:
        state = f"every {watch.get('every_minutes')} min" if watch.get("enabled") else "off"
        click.echo(f"  watch {state}, last checked {watch.get('last_checked_at') or 'never'}")


@_command("metrics")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit the values as JSON.")
def cluster_metrics(ctx, cluster, as_json):
    """Show CPU / memory / disk / load for a managed DB cluster right now.

    Read through operations.do (the same series behind DigitalOcean's 'CPU is running high' emails).
    CLUSTER is an id or name (see `operationsdo do databases list`).

        operationsdo do databases metrics pgcluster1
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    health = dbs.health(target["id"], "1h") or {}
    metrics = health.get("metrics") or {}
    now = {key: (metrics.get(key) or {}).get("now") for key in ("cpu", "memory", "disk", "load_15")}
    if as_json:
        click.echo(json.dumps({
            "cluster": target.get("name"), "id": target.get("id"),
            "cpu_percent": now["cpu"], "mem_used_percent": now["memory"],
            "disk_used_percent": now["disk"], "load_15": now["load_15"],
            "connections": health.get("connections"),
        }, indent=2))
        return

    def bar(pct):
        if pct is None:
            return "?"
        flag = "  <-- HIGH" if pct >= 90 else ("  (elevated)" if pct >= 75 else "")
        return f"{pct:5.1f}%{flag}"

    click.echo(f"{target.get('name')}  ({target.get('id')})")
    click.echo(f"  CPU        {bar(now['cpu'])}")
    click.echo(f"  Memory     {bar(now['memory'])}")
    click.echo(f"  Disk       {bar(now['disk'])}")
    if now["load_15"] is not None:
        click.echo(f"  Load       {now['load_15']:.2f} (15m)")
    conn = health.get("connections")
    if conn:
        click.echo(f"  Conns      {conn.get('now')} of {conn.get('limit')}")


@_command("history")
@click.argument("cluster")
@click.option("--since", default="6h", show_default=True,
              help="How far back to look: 30m, 6h, 2d, 1w (up to 7 days).")
@click.option("--metric", "metrics", multiple=True,
              type=click.Choice(sorted(set(HEALTH_METRICS) | set(monitoring.DB_METRICS))),
              help="Metric to plot; repeatable. Default: cpu, memory, disk, load_15.")
@click.option("--json", "as_json", is_flag=True, help="Emit the series as JSON.")
def cluster_history(ctx, cluster, since, metrics, as_json):
    """Plot a managed DB cluster's metrics OVER TIME — what the alert email saw.

    `metrics` reads the cluster's state now, which is the wrong tool once an alert has fired: by the
    time you read the mail the spike is over. This reads the stored history (through operations.do),
    so the spike is still there to look at.

        operationsdo do databases history shopappprod --since 24h
        operationsdo do databases history shopappprod --since 2h --metric cpu
    """
    unknown = [m for m in metrics if m not in HEALTH_METRICS]
    if unknown:
        _not_available(f"the {', '.join(unknown)} series (operations.do serves cpu, memory, disk "
                       "and load_15)")
    seconds = monitoring.parse_window(since)
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    health = dbs.health(target["id"], _range_for(seconds)) or {}
    chosen = [HEALTH_METRICS[m] for m in metrics] or ["cpu", "memory", "disk", "load_15"]
    collected = {}
    for key in dict.fromkeys(chosen):
        series = [(int(ts), float(v)) for ts, v in
                  (((health.get("metrics") or {}).get(key) or {}).get("series") or [])
                  if v is not None]
        if series:
            cutoff = series[-1][0] - seconds
            series = [(ts, v) for ts, v in series if ts >= cutoff]
        collected[_MONITORING_NAME[key]] = series
    if as_json:
        click.echo(monitoring.history_json(target.get("name"), target.get("id"), since, collected))
        return
    monitoring.render_history(target.get("name"), target.get("id"), since, collected)


@_command("events")
@click.argument("cluster")
@click.option("-n", "--limit", default=20, show_default=True)
@click.option("--json", "as_json", is_flag=True)
def cluster_events(ctx, cluster, limit, as_json):
    """DigitalOcean's event log for the cluster (maintenance, resize, failover…), newest first."""
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    events = (dbs.events(target["id"]) or {}).get("events") or []
    if as_json:
        click.echo(json.dumps(events, indent=2))
        return
    if not events:
        click.echo(f"{target.get('name')}: no events.")
        return
    for event in events[:limit]:
        click.echo(f"  {event.get('created_at', '?'):25s}  {event.get('description') or event.get('type')}")


# ── alerts ──────────────────────────────────────────────────────────────────────


class _AlertsGroup(click.Group):
    """``alerts <cluster>`` shows them; ``alerts add|on|off|rm|watch|recommended|check …`` change them."""

    def parse_args(self, ctx, args):
        if args and args[0] not in self.commands and not args[0].startswith("-"):
            args = ["show", *args]
        return super().parse_args(ctx, args)


@databases_group.group("alerts", cls=_AlertsGroup)
def alerts_group():
    """A cluster's alert rules (ours and DigitalOcean's), the watch, and its problems.

    \b
        operationsdo do databases alerts pgcluster1
        operationsdo do databases alerts add pgcluster1 --metric cpu --above 80 --for 10m
        operationsdo do databases alerts off pgcluster1 <rule-id>
        operationsdo do databases alerts watch pgcluster1 --every 10 --email off
        operationsdo do databases alerts recommended pgcluster1
    """


def _alerts_command(name, **kwargs):
    def decorator(fn):
        return alerts_group.command(name, **kwargs)(click.pass_context(_ops_errors(fn)))

    return decorator


@_alerts_command("show")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True)
def alerts_show(ctx, cluster, as_json):
    """Rules, the watch, and the problems (open first)."""
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    alerts = dbs.alerts(target["id"]) or {}
    if as_json:
        click.echo(json.dumps(alerts, indent=2))
        return
    click.echo(f"{target.get('name')}  ({target.get('id')})")
    watch = alerts.get("watch") or {}
    state = f"every {watch.get('every_minutes')} min" if watch.get("enabled") else "off"
    email = f"on ({watch.get('email_to') or 'account email'})" if watch.get("notify_email") else "off"
    click.echo(f"  watch {state} · email {email} · last checked {watch.get('last_checked_at') or 'never'}")

    click.echo("\n  operations.do rules")
    rules = alerts.get("rules") or []
    if not rules:
        click.echo("    none")
    for rule in rules:
        flags = " ".join(f for f in ("FIRING" if rule.get("firing") else "",
                                      "off" if not rule.get("enabled", True) else "",
                                      "recommended" if rule.get("recommended") else "") if f)
        click.echo(f"    {rule.get('id')}  {rule.get('metric')} {rule.get('compare')} "
                   f"{rule.get('value')} for {rule.get('window_minutes')} min  {flags}".rstrip())
    if alerts.get("recommended_missing"):
        click.echo(f"    (some recommended rules are missing: operationsdo do databases alerts "
                   f"recommended {target.get('name')})")

    click.echo("\n  DigitalOcean rules")
    if alerts.get("do_rules_error"):
        click.secho(f"    {alerts['do_rules_error']}", fg="yellow")
    do_rules = alerts.get("do_rules") or []
    if not do_rules and not alerts.get("do_rules_error"):
        click.echo("    none")
    for rule in do_rules:
        also = ", ".join(a.get("name", "?") for a in rule.get("also_applies_to") or [])
        click.echo(f"    {rule.get('uuid')}  {rule.get('metric')} {rule.get('compare')} "
                   f"{rule.get('value')} for {rule.get('window')}  "
                   f"{'' if rule.get('enabled', True) else 'off  '}→ {', '.join(rule.get('emails') or [])}"
                   + (f"  (also: {also})" if also else ""))

    click.echo("\n  problems")
    problems = alerts.get("problems") or []
    if not problems:
        click.echo("    none in the last 180 days")
    for p in problems[:20]:
        state = "OPEN  " if not p.get("ended_at") else "closed"
        click.echo(f"    {state} {p.get('started_at', '?')}  {p.get('message')}  "
                   f"(peak {p.get('peak_value')}, {p.get('source')})")


def _window_minutes(text: str) -> int:
    match = re.fullmatch(r"\s*(\d+)\s*(m|min|h)?\s*", text or "")
    if not match:
        raise click.BadParameter("use 10m, 20m, 30m or 1h", param_hint="--for")
    value = int(match.group(1)) * (60 if match.group(2) == "h" else 1)
    if value not in (10, 20, 30, 60):
        raise click.BadParameter("choose 10m, 20m, 30m or 1h", param_hint="--for")
    return value


@_alerts_command("add")
@click.argument("cluster")
@click.option("--metric", required=True,
              type=click.Choice(["cpu", "memory", "disk", "load_15", "connections"]))
@click.option("--above", type=float, default=None, help="Fire when the value is above this.")
@click.option("--below", type=float, default=None, help="Fire when the value is below this.")
@click.option("--for", "window", default="10m", show_default=True,
              help="How long it must stay crossed: 10m, 20m, 30m or 1h.")
@click.option("--off", "disabled", is_flag=True, help="Create it switched off.")
def alerts_add(ctx, cluster, metric, above, below, window, disabled):
    """Add one of operations.do's rules (changes nothing on the cluster)."""
    if (above is None) == (below is None):
        raise click.UsageError("Give exactly one of --above or --below.")
    minutes = _window_minutes(window)
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    rule = dbs.create_rule(target["id"], metric=metric,
                           compare="above" if above is not None else "below",
                           value=above if above is not None else below, window_minutes=minutes,
                           enabled=False if disabled else None) or {}
    click.echo(f"Added rule {rule.get('id')}: {metric} {rule.get('compare')} {rule.get('value')} "
               f"for {minutes} min on {target.get('name')}.")


def _find_rule(alerts: dict, ref: str):
    """``("ours", rule)`` or ``("do", rule)`` for an id (or a unique prefix of one)."""
    found = []
    for kind, key, rules in (("ours", "id", alerts.get("rules") or []),
                             ("do", "uuid", alerts.get("do_rules") or [])):
        for rule in rules:
            rid = str(rule.get(key) or "")
            if rid == ref:
                return kind, rule
            if len(ref) >= 4 and rid.startswith(ref):
                found.append((kind, rule))
    if len(found) == 1:
        return found[0]
    if found:
        raise click.ClickException(f"{ref!r} matches several rules; give more of the id.")
    raise click.ClickException(f"No rule {ref!r} on this cluster (see `operationsdo do databases alerts`).")


def _do_rule_body(rule: dict, **override) -> dict:
    body = {k: rule.get(k) for k in ("metric", "compare", "value", "window", "emails", "enabled")}
    body["emails"] = list(body.get("emails") or [])
    body.update(override)
    return body


def _switch_rule(ctx, cluster, rule_id, enabled: bool, yes: bool):
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    kind, rule = _find_rule(dbs.alerts(target["id"]) or {}, rule_id)
    word = "on" if enabled else "off"
    if kind == "ours":
        dbs.update_rule(target["id"], rule["id"], enabled=enabled)
        click.echo(f"Rule {rule['id']} is {word}.")
        return
    name = _confirm_cluster(target, yes, f"Switch DigitalOcean's rule {rule['uuid']} {word} on "
                                          f"{target.get('name')}?")
    dbs.update_do_rule(target["id"], rule["uuid"], confirm_name=name,
                       **_do_rule_body(rule, enabled=enabled))
    click.echo(f"DigitalOcean rule {rule['uuid']} is {word}.")


@_alerts_command("on")
@click.argument("cluster")
@click.argument("rule_id")
@click.option("--yes", is_flag=True, help="A DigitalOcean rule: send the cluster's name without asking.")
def alerts_on(ctx, cluster, rule_id, yes):
    """Switch a rule on (ours, or DigitalOcean's by its uuid)."""
    _switch_rule(ctx, cluster, rule_id, True, yes)


@_alerts_command("off")
@click.argument("cluster")
@click.argument("rule_id")
@click.option("--yes", is_flag=True, help="A DigitalOcean rule: send the cluster's name without asking.")
def alerts_off(ctx, cluster, rule_id, yes):
    """Switch a rule off (ours, or DigitalOcean's by its uuid)."""
    _switch_rule(ctx, cluster, rule_id, False, yes)


@_alerts_command("rm")
@click.argument("cluster")
@click.argument("rule_id")
@click.option("--yes", is_flag=True, help="A DigitalOcean rule: send the cluster's name without asking.")
def alerts_rm(ctx, cluster, rule_id, yes):
    """Delete a rule (ours, or DigitalOcean's by its uuid)."""
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    kind, rule = _find_rule(dbs.alerts(target["id"]) or {}, rule_id)
    if kind == "ours":
        dbs.delete_rule(target["id"], rule["id"])
        click.echo(f"Deleted rule {rule['id']}.")
        return
    name = _confirm_cluster(target, yes, f"Delete DigitalOcean's rule {rule['uuid']} on "
                                          f"{target.get('name')}?")
    dbs.delete_do_rule(target["id"], rule["uuid"], confirm_name=name)
    click.echo(f"Deleted DigitalOcean rule {rule['uuid']}.")


@_alerts_command("watch")
@click.argument("cluster")
@click.option("--every", type=click.Choice(["5", "10", "15", "30", "60"]), default=None,
              help="Minutes between checks.")
@click.option("--email", type=click.Choice(["on", "off"]), default=None,
              help="Email when a problem opens or closes (off by default).")
@click.option("--to", "email_to", default=None, help="Where the email goes (default: the account's).")
@click.option("--on/--off", "enabled", default=None, help="Switch the watch on or off.")
def alerts_watch(ctx, cluster, every, email, email_to, enabled):
    """Read or change the cluster's watch (operations.do's check every N minutes)."""
    settings = {}
    if enabled is not None:
        settings["enabled"] = enabled
    if every is not None:
        settings["every_minutes"] = int(every)
    if email is not None:
        settings["notify_email"] = email == "on"
    if email_to is not None:
        settings["email_to"] = email_to
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    watch = (dbs.update_watch(target["id"], **settings) if settings
             else (dbs.alerts(target["id"]) or {}).get("watch")) or {}
    state = f"every {watch.get('every_minutes')} min" if watch.get("enabled") else "off"
    click.echo(f"{target.get('name')}: watch {state}, email "
               f"{'on' if watch.get('notify_email') else 'off'}"
               + (f" to {watch['email_to']}" if watch.get("email_to") else "") + ".")


@_alerts_command("recommended")
@click.argument("cluster")
def alerts_recommended(ctx, cluster):
    """Put back the recommended rules that are missing (CPU, memory, disk 80-85 %, connections 90 %)."""
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    rules = (dbs.restore_recommended_rules(target["id"]) or {}).get("rules") or []
    if not rules:
        click.echo(f"{target.get('name')} already has every recommended rule.")
        return
    for rule in rules:
        click.echo(f"  + {rule.get('metric')} {rule.get('compare')} {rule.get('value')} "
                   f"for {rule.get('window_minutes')} min  ({rule.get('id')})")


@_alerts_command("check")
@click.argument("cluster")
def alerts_check(ctx, cluster):
    """Run the check now: what opened, what closed, how many are firing."""
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    result = dbs.check_now(target["id"]) or {}
    for p in result.get("opened") or []:
        click.secho(f"  opened  {p.get('message')}", fg="red")
    for p in result.get("closed") or []:
        click.secho(f"  closed  {p.get('message')}", fg="green")
    click.echo(f"{target.get('name')}: {result.get('firing', 0)} firing "
               f"(checked {result.get('checked_at', '?')}).")
    if result.get("firing"):
        ctx.exit(1)


# ── size ────────────────────────────────────────────────────────────────────────


def _vcpu(plan: dict):
    if plan.get("vcpu") is not None:
        return plan["vcpu"]
    found = re.search(r"(\d+)vcpu", plan.get("size") or "")
    return int(found.group(1)) if found else None


@_command("plans")
@click.argument("cluster")
@click.option("--all", "show_all", is_flag=True, help="Show every available size, not just upgrades.")
@click.option("--json", "as_json", is_flag=True)
def cluster_plans(ctx, cluster, show_all, as_json):
    """List resize options (size, vCPU, RAM, monthly price) for a managed DB.

    Marks the CURRENT plan and, by default, only sizes >= current vCPU (upgrades).

        operationsdo do databases plans pgcluster1
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    data = dbs.plans(target["id"]) or {}
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    current = data.get("current") or {}
    plans = data.get("plans") or []
    cur_plan = next((p for p in plans if p.get("current")), {"size": current.get("size")})
    cur_vcpu = _vcpu(cur_plan)
    cur_price = current.get("monthly_usd")
    click.echo(f"{target.get('name')}  engine={target.get('engine', '?')} nodes={current.get('num_nodes', '?')}")
    click.echo(f"current: {current.get('size')}" + (f"  ${cur_price}/mo" if cur_price is not None else ""))
    click.echo("")
    click.echo(f"{'SIZE':22s}  {'vCPU':>4s}  {'RAM':>6s}  {'$/mo':>7s}  {'Δ/mo':>7s}")
    for plan in plans:
        vcpu = _vcpu(plan)
        if not show_all and not plan.get("current") and (vcpu is None or (cur_vcpu and vcpu < cur_vcpu)):
            continue
        price = plan.get("monthly_usd")
        pstr = f"${price}" if price is not None else "—"
        dstr = (f"{price - cur_price:+}" if price is not None and cur_price is not None else "—")
        mark = "  <-- current" if plan.get("current") else ""
        ram = f"{plan.get('memory_gb', '?')}GB"
        click.echo(f"{plan.get('size', '?'):22s}  {str(vcpu or '?'):>4s}  {ram:>6s}  {pstr:>7s}  "
                   f"{dstr:>7s}{mark}")
    if data.get("node_options"):
        click.echo(f"\nnodes: {', '.join(str(n) for n in data['node_options'])}")
    click.echo(f"Resize with: operationsdo do databases resize {target.get('name')} <size>")


@_command("resize")
@click.argument("cluster")
@click.argument("size")
@click.option("--nodes", type=int, default=None, help="Node count (default: keep current).")
@click.option("--yes", is_flag=True, help="Send the cluster's name without asking.")
def cluster_resize(ctx, cluster, size, nodes, yes):
    """Resize a managed DB cluster to SIZE (a slug from `operationsdo do databases plans`).

    Scaling UP is online with a short failover (seconds of write interruption). Storage/RAM can grow
    but NOT shrink below current usage. You type the cluster's name to confirm.

        operationsdo do databases resize pgcluster1 db-s-2vcpu-4gb
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    data = dbs.plans(target["id"]) or {}
    current = data.get("current") or {}
    cur, cur_nodes = current.get("size"), current.get("num_nodes") or 1
    tgt_nodes = nodes if nodes is not None else cur_nodes
    name = target.get("name")
    if size == cur and tgt_nodes == cur_nodes:
        click.echo(f"{name} is already {cur} x{cur_nodes}. Nothing to do.")
        return
    plan = next((p for p in data.get("plans") or [] if p.get("size") == size), None)
    if plan is None and data.get("plans"):
        raise click.ClickException(f"{size} is not offered for {name} "
                                   f"(see `operationsdo do databases plans {name} --all`).")
    price = (plan or {}).get("monthly_usd")
    click.echo(f"{name}: {cur} x{cur_nodes}  ->  {size} x{tgt_nodes}"
               + (f"   (${price}/mo per node)" if price is not None else ""))
    click.echo("Scaling up is online with a brief failover (a few seconds of write interruption).")
    if ctx.obj.get("dry_run"):
        click.echo(f"[dry-run] would resize {name} to {size} x{tgt_nodes} through operations.do")
        return
    confirm = _confirm_cluster(target, yes, f"Resize {name} to {size} x{tgt_nodes}?")
    result = dbs.resize(target["id"], size=size, num_nodes=tgt_nodes, confirm_name=confirm) or {}
    click.echo(f"Resize started: {result.get('from', cur)} -> {result.get('to', size)}. "
               f"Track it with: operationsdo do databases health {name}")


# ── settings and trusted sources ────────────────────────────────────────────────


@_command("settings")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True)
def cluster_settings(ctx, cluster, as_json):
    """Maintenance window, trusted sources, storage autoscale, engine settings, version, tags."""
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    s = dbs.settings(target["id"]) or {}
    if as_json:
        click.echo(json.dumps(s, indent=2))
        return
    shared = click.style("  SHARED PRODUCTION", fg="red", bold=True) if s.get("shared") else ""
    click.echo(f"{target.get('name')}  ({target.get('id')}){shared}")
    m = s.get("maintenance") or {}
    click.echo(f"  maintenance   {m.get('day', '?')} {m.get('hour', '?')}"
               + ("  (pending)" if m.get("pending") else ""))
    a = s.get("autoscale")
    click.echo("  autoscale     " + ("not offered" if a is None else
                                     f"on at {a.get('threshold_percent')} %, +{a.get('increment_gib')} GiB"
                                     if a.get("enabled") else "off"))
    click.echo(f"  version       {s.get('version', '?')}")
    click.echo(f"  tags          {', '.join(s.get('tags') or []) or '—'}")
    project = s.get("project") or {}
    click.echo(f"  project       {project.get('name') or '—'}")
    sources = s.get("trusted_sources") or []
    click.echo(f"  trusted       {len(sources) or 'none — not restricted by source'}")
    for src in sources:
        click.echo(f"    {src.get('type', '?'):8s} {src.get('value', '?')}"
                   + (f"  ({src['label']})" if src.get("label") else ""))
    engine = s.get("engine_settings") or {}
    if engine:
        click.echo("  engine settings")
        for key in sorted(engine):
            click.echo(f"    {key} = {engine[key]}")


DAYS = {"mon": "monday", "tue": "tuesday", "wed": "wednesday", "thu": "thursday",
        "fri": "friday", "sat": "saturday", "sun": "sunday"}


def _maintenance(text: str) -> dict:
    match = re.fullmatch(r"\s*([a-zA-Z]+)\s+(\d{1,2}):(\d{2})\s*", text or "")
    day = DAYS.get((match.group(1) or "")[:3].lower()) if match else None
    if not match or not day or int(match.group(2)) > 23 or int(match.group(3)) > 59:
        raise click.BadParameter('use "<day> HH:MM", e.g. "sun 03:00"', param_hint="--maintenance")
    return {"day": day, "hour": f"{int(match.group(2)):02d}:{match.group(3)}"}


def _engine_value(raw: str):
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def _print_changes(result: dict) -> None:
    changed = (result or {}).get("changed") or []
    if not changed:
        click.echo("Nothing changed.")
    for c in changed:
        click.echo(f"  {c.get('field')}: {json.dumps(c.get('before'))} -> {json.dumps(c.get('after'))}")


@_command("set")
@click.argument("cluster")
@click.option("--maintenance", default=None, help='Maintenance window, e.g. "sun 03:00" (UTC).')
@click.option("--autoscale", type=click.Choice(["on", "off"]), default=None, help="Storage autoscale.")
@click.option("--autoscale-threshold", type=int, default=None, help="Grow at this disk %.")
@click.option("--autoscale-increment", type=int, default=None, help="Grow by this many GiB.")
@click.option("--setting", "engine", multiple=True, metavar="KEY=VALUE",
              help="An engine setting DigitalOcean allows (repeatable).")
@click.option("--tag", "tags", multiple=True, help="Replace the tags (repeatable).")
@click.option("--version", default=None, help="Upgrade to this major version.")
@click.option("--yes", is_flag=True, help="Send the cluster's name without asking.")
def cluster_set(ctx, cluster, maintenance, autoscale, autoscale_threshold, autoscale_increment,
                engine, tags, version, yes):
    """Change the cluster's settings; shows before -> after.

        operationsdo do databases set pgcluster1 --maintenance "sun 03:00" --autoscale on
    """
    changes = {}
    if maintenance:
        changes["maintenance"] = _maintenance(maintenance)
    if autoscale or autoscale_threshold is not None or autoscale_increment is not None:
        scale = {}
        if autoscale:
            scale["enabled"] = autoscale == "on"
        if autoscale_threshold is not None:
            scale["threshold_percent"] = autoscale_threshold
        if autoscale_increment is not None:
            scale["increment_gib"] = autoscale_increment
        changes["autoscale"] = scale
    if engine:
        pairs = {}
        for item in engine:
            if "=" not in item:
                raise click.BadParameter(f"{item!r}: use KEY=VALUE", param_hint="--setting")
            key, value = item.split("=", 1)
            pairs[key.strip()] = _engine_value(value.strip())
        changes["engine_settings"] = pairs
    if tags:
        changes["tags"] = list(tags)
    if version:
        changes["version"] = version
    if not changes:
        raise click.UsageError("Nothing to change: give --maintenance, --autoscale, --setting, --tag or --version.")
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    click.echo(f"{target.get('name')}: {json.dumps(changes)}")
    if ctx.obj.get("dry_run"):
        click.echo("[dry-run] would PATCH the settings through operations.do")
        return
    name = _confirm_cluster(target, yes, f"Change these settings on {target.get('name')}?")
    _print_changes(dbs.update_settings(target["id"], confirm_name=name, **changes))


@_command("firewall")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit the trusted sources as JSON.")
def show_firewall(ctx, cluster, as_json):
    """Show a cluster's trusted sources.

    An EMPTY list is not a misconfiguration — it means no source restriction, so the cluster accepts
    connections from anywhere that has the password, over TLS. A NON-empty list means every client
    must be named explicitly, and a new droplet will be refused until it is added.
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    rules = (dbs.settings(target["id"]) or {}).get("trusted_sources") or []
    if as_json:
        click.echo(json.dumps(rules, indent=2))
        return
    if not rules:
        click.echo("No trusted-source rules — the cluster is not restricted by source.")
        click.echo("(Reachable from anywhere with the password over TLS.)")
        return
    click.echo(f"{'TYPE':10s}  {'VALUE':40s}  LABEL")
    for rule in rules:
        click.echo(f"{rule.get('type', '?'):10s}  {str(rule.get('value', '?')):40s}  {rule.get('label') or ''}")


def _droplet_id(ops, ref: str, sources: list) -> str:
    """A droplet name or id -> its id. The trusted sources' labels first, then operations.do's machines."""
    if ref.isdigit():
        return ref
    for src in sources:
        if src.get("type") == "droplet" and src.get("label") == ref:
            return str(src.get("value"))
    try:
        machines = ops.machines.list() or []
    except OperationsError as exc:
        raise click.ClickException(
            f"Could not look up droplet {ref!r} through operations.do ({_error_text(exc)}). "
            "Pass the droplet's id instead.") from None
    matches = [m for m in machines if m.get("name") == ref]
    if not matches:
        raise click.ClickException(f"No droplet named {ref!r} on this account.")
    if len(matches) > 1:
        ids = ", ".join(str(m.get("id")) for m in matches)
        raise click.ClickException(f"Several droplets are named {ref!r} ({ids}); pass the id.")
    return str(matches[0]["id"])


def _plain_sources(sources: list) -> list:
    return [{"type": s["type"], "value": str(s["value"])} for s in sources]


@_command("allow-droplet")
@click.argument("cluster")
@click.option("--droplet", "droplet_ref", required=True, help="Droplet name or id to trust.")
@click.option("--yes", is_flag=True, help="Send the cluster's name without asking.")
def allow_droplet(ctx, cluster, droplet_ref, yes):
    """Add a droplet to a cluster's trusted sources.

    Run this BEFORE pointing an app on that droplet at the database, otherwise the first deploy fails
    with connection timeouts. The write replaces the whole list, so this reads it, appends, and writes
    it back.
    """
    ops = _ops(ctx)
    dbs = ops.do.databases
    target = _cluster(dbs, cluster)
    existing = (dbs.settings(target["id"]) or {}).get("trusted_sources") or []
    droplet_id = _droplet_id(ops, droplet_ref, existing)
    if any(r.get("type") == "droplet" and str(r.get("value")) == droplet_id for r in existing):
        click.echo(f"Droplet {droplet_id} is already a trusted source. Nothing to do.")
        return
    if not existing:
        click.echo("This cluster currently has NO trusted-source rules, i.e. it is open to any "
                   "client with the password. Adding a rule switches it to allow-list mode and "
                   "will BLOCK every other client that is not listed.")
    rules = _plain_sources(existing) + [{"type": "droplet", "value": droplet_id}]
    click.echo(f"rules: {len(existing)} -> {len(rules)} (adding droplet {droplet_id})")
    if ctx.obj.get("dry_run"):
        click.echo("[dry-run] would write the updated trusted sources")
        return
    name = _confirm_cluster(target, yes, f"Add droplet {droplet_id} to {target.get('name')}'s trusted sources?")
    _print_changes(dbs.update_settings(target["id"], confirm_name=name, trusted_sources=rules))
    click.echo(f"Verify with: operationsdo do databases firewall {target.get('name')}")


@_command("deny-droplet")
@click.argument("cluster")
@click.option("--droplet", "droplet_ref", required=True, help="Droplet name or id to remove.")
@click.option("--yes", is_flag=True, help="Send the cluster's name without asking.")
def deny_droplet(ctx, cluster, droplet_ref, yes):
    """Remove a droplet from a cluster's trusted sources (decommissioning)."""
    ops = _ops(ctx)
    dbs = ops.do.databases
    target = _cluster(dbs, cluster)
    existing = (dbs.settings(target["id"]) or {}).get("trusted_sources") or []
    droplet_id = _droplet_id(ops, droplet_ref, existing)
    remaining = [r for r in existing
                 if not (r.get("type") == "droplet" and str(r.get("value")) == droplet_id)]
    if len(remaining) == len(existing):
        click.echo(f"Droplet {droplet_id} is not a trusted source. Nothing to do.")
        return
    click.echo(f"rules: {len(existing)} -> {len(remaining)} (removing droplet {droplet_id})")
    if ctx.obj.get("dry_run"):
        click.echo("[dry-run] would write the updated trusted sources")
        return
    name = _confirm_cluster(target, yes, f"Remove droplet {droplet_id} from {target.get('name')}'s trusted sources?")
    _print_changes(dbs.update_settings(target["id"], confirm_name=name,
                                       trusted_sources=_plain_sources(remaining)))
    click.echo(f"Verify with: operationsdo do databases firewall {target.get('name')}")


# ── connection pools ────────────────────────────────────────────────────────────
#
# A managed cluster has a hard `max_connections`, and the limit is CLUSTER-wide — one app opening too
# many connections locks every other database on the cluster out with:
#
#     FATAL: remaining connection slots are reserved for roles with the SUPERUSER attribute
#
# A pool (PgBouncer, run by DigitalOcean) multiplexes: in `transaction` mode a server connection is held
# only for a transaction. The pool RESERVES its size from the same limit, so it is a reallocation, not
# free capacity — `pools` prints what is left for everyone else.

#: DigitalOcean pool modes. `transaction` is the one that saves connections; it forbids session state
#: (LISTEN/NOTIFY, advisory locks, server-side cursors, session SET, temp tables).
POOL_MODES = ("transaction", "session", "statement")


@_command("pools")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit operations.do's answer.")
def list_pools(ctx, cluster, as_json):
    """List a cluster's connection pools, and what they leave for everything else.

        operationsdo do databases pools pgcluster1
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    data = dbs.pools(target["id"]) or {}
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    pools = data.get("pools") or []
    click.echo(f"{target.get('name')}  ({target.get('id')})")
    if not pools:
        click.echo("\n  No connection pools. Every client connects directly, so each app "
                   "process\n  holds its own slice of the cluster's connection limit.")
    else:
        click.echo(f"\n  {'NAME':24s}  {'DB':18s}  {'USER':14s}  {'MODE':12s}  SIZE  USED BY")
        for pool in pools:
            used = ", ".join(u.get("client_name", "?") for u in pool.get("used_by") or []) or "-"
            click.echo(f"  {pool.get('name', '?'):24s}  {pool.get('db', '?'):18s}  "
                       f"{pool.get('user') or '-':14s}  {pool.get('mode', '?'):12s}  "
                       f"{str(pool.get('size', '?')):4s}  {used}")
            if pool.get("uri"):
                click.echo(f"      {pool['uri']}")
    reserved = data.get("reserved")
    if reserved is None:
        reserved = sum(int(p.get("size") or 0) for p in pools)
    click.echo(f"\n  {reserved} connection(s) reserved by pools.")
    if data.get("limit") is not None:
        click.echo(f"  limit {data['limit']}, {data.get('left')} left for everything else.")
    click.echo("  Pools reserve from the cluster limit — they reallocate capacity, not add it.")


@_command("pool-create")
@click.argument("cluster")
@click.option("--name", "pool_name", required=True, help="Name for the pool (becomes the database name in the connection URI).")
@click.option("--db", "db_name", required=True, help="Database the pool fronts.")
@click.option("--user", "db_user", required=True, help="Database user the pool connects as.")
@click.option("--size", type=int, required=True, help="Server connections the pool reserves from the cluster limit.")
@click.option("--mode", type=click.Choice(POOL_MODES), default="transaction", show_default=True)
@click.option("--yes", is_flag=True, help="Send the cluster's name without asking.")
@click.option("--json", "as_json", is_flag=True, help="Emit the pool (without its password).")
def create_pool(ctx, cluster, pool_name, db_name, db_user, size, mode, yes, as_json):
    """Create a connection pool in front of one database.

        operationsdo do databases pool-create pgcluster1 --name appdb-pool \\
            --db appdb --user adsapp --size 12

    The pool's URI differs from the direct one in two ways: a different PORT, and the POOL NAME in
    place of the database name. Keep migrations and anything reading `pg_stat_activity` on the DIRECT
    URI. The URI with the password is written to ./<pool>.uri (mode 0600), not printed.
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    if ctx.obj.get("dry_run"):
        click.echo(f"[dry-run] would create pool {pool_name!r} ({mode}, size {size}) on {target.get('name')}")
        return
    name = _confirm_cluster(target, yes, f"Create pool {pool_name!r} ({mode}, size {size}) on "
                                         f"{target.get('name')}? It reserves {size} connection(s).")
    result = dbs.create_pool(target["id"], name=pool_name, db=db_name, user=db_user, size=int(size),
                             mode=mode, confirm_name=name) or {}
    pool = result.get("pool") or {}
    if as_json:
        click.echo(json.dumps(pool, indent=2))
    else:
        click.echo(f"Created pool {pool_name!r} on {target.get('name')} — {mode} mode, size {size}.")
        if pool.get("uri"):
            click.echo(f"\n  {pool['uri']}\n")
    if result.get("uri_shown_once"):
        path = _write_secret(pool_name, result["uri_shown_once"], "uri")
        click.echo(f"  The URI with its password is in {path} (mode 0600) — operations.do shows it once.",
                   err=as_json)
    if not as_json:
        click.echo("  Point the app's DATABASE URI at that. Keep alembic and pg_stat_activity "
                   "tools\n  on the direct URI.")


@_command("pool-delete")
@click.argument("cluster")
@click.argument("pool_name")
@click.option("--yes", is_flag=True, help="Send the pool's name without asking.")
@click.option("--force", is_flag=True, help="Delete it even when a client's rc points at it.")
def delete_pool(ctx, cluster, pool_name, yes, force):
    """Delete a connection pool.

    Anything still pointed at the pool's URI stops connecting the moment this runs, so repoint the apps
    first. operations.do refuses while a client's rc points at the pool, unless --force.
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    if not yes:
        click.echo(f"Delete pool {pool_name!r} from {target.get('name')}? Anything using its URI will fail.")
        typed = click.prompt(f"Type the pool's name ({pool_name}) to confirm", default="",
                             show_default=False)
        if typed.strip() != pool_name:
            raise click.ClickException("The name did not match: nothing changed.")
    try:
        dbs.delete_pool(target["id"], pool_name, confirm_name=pool_name, force=force)
    except OperationsError as exc:
        if exc.status_code != 409 or force:
            raise
        payload = exc.payload or {}
        used_by = ((payload.get("data") or {}).get("used_by") or payload.get("used_by") or [])
        click.secho(exc.message, fg="yellow")
        for client in used_by:
            click.echo(f"  used by {client.get('client_name', '?')}")
        if yes:
            raise click.ClickException("Repoint those apps first, or pass --force.") from None
        click.confirm("Delete it anyway?", abort=True)
        dbs.delete_pool(target["id"], pool_name, confirm_name=pool_name, force=True)
    click.echo(f"Deleted pool {pool_name!r} from {target.get('name')}.")


@_command("connections")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit the values as JSON.")
def cluster_connections(ctx, cluster, as_json):
    """How many connections the cluster is using, and how close to the limit that is.

    Connection exhaustion is a CLUSTER-wide failure with an app-specific-looking error — every
    database starts refusing with "remaining connection slots are reserved for roles with the
    SUPERUSER attribute". So the useful number is how much of the shared limit is left.

        operationsdo do databases connections pgcluster1
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    conn = (dbs.health(target["id"], "1h") or {}).get("connections")
    if as_json:
        click.echo(json.dumps({"cluster": target.get("name"), "id": target.get("id"),
                               "connections": conn}, indent=2))
        return
    click.echo(f"{target.get('name')}  ({target.get('id')})")
    if not conn or conn.get("now") is None:
        # Deliberately no usage figure: "0 in use" from a reading that simply did not come back
        # reads as plenty of headroom at exactly the moment someone is checking.
        click.echo("\n  operations.do could not read the connection count for this cluster "
                   "(Redis/Valkey, or the exporter did not answer) — try again shortly.")
        return
    now, limit = conn.get("now"), conn.get("limit")
    click.echo(f"  in use   {now}" + (f" of {limit}  — {limit - now} free" if limit else "")
               + f"   {_level(conn.get('level'))}")
    if limit and now / limit >= 0.9:
        click.echo("\n  ** over 90% of the limit — other databases on this cluster will\n"
                   "     start failing to connect. Consider `operationsdo do databases pool-create`. **")
    click.echo("\n  (per-database counts are not available through operations.do yet)")


# ── users ───────────────────────────────────────────────────────────────────────
#
# Creating the user is the easy half. The three ways it then fails are not interchangeable:
#
#   permission denied for table X    -> no DML grant           (GRANT fixes it)
#   permission denied for schema     -> no CREATE on schema    (GRANT fixes it)
#   must be owner of table X         -> not the OWNER          (GRANT does NOT fix it)
#
# So `user-create` runs operations.do's protocol: it reads who owns the database, the schema and the
# tables, picks the shape (0 empty -> the user owns it; A an app role owns the tables -> join it;
# B doadmin owns them -> move them to a NOLOGIN owner role and join that), shows the statements, runs
# them after you confirm, then four probes prove the user can migrate.


@_command("users")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit operations.do's answer (no passwords).")
def list_users(ctx, cluster, as_json):
    """List a cluster's database users, and which clients connect as each (no passwords)."""
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    users = (dbs.users(target["id"]) or {}).get("users") or []
    if as_json:
        click.echo(json.dumps(users, indent=2))
        return
    click.echo(f"{target.get('name')}  ({target.get('id')})\n")
    click.echo(f"  {'NAME':28s}  {'ROLE':8s}  USED BY")
    for user in sorted(users, key=lambda u: u.get("name", "")):
        used = ", ".join(u.get("client_name", "?") for u in user.get("used_by") or []) or "-"
        click.echo(f"  {user.get('name', '?'):28s}  {user.get('role', '?'):8s}  {used}")


def _password_of(result: dict) -> str | None:
    user = result.get("user")
    return (result.get("password_shown_once") or result.get("password")
            or (user.get("password") if isinstance(user, dict) else None))


@_command("user-create")
@click.argument("cluster")
@click.option("--name", "user_name", required=True, help="Login role to create.")
@click.option("--db", "db_name", required=True, help="Database the user will migrate.")
@click.option("--owner-role", default=None, hidden=True,
              help="Ignored: operations.do's plan picks the owner role.")
@click.option("--reassign", is_flag=True, hidden=True,
              help="Ignored: operations.do's plan decides (shape B).")
@click.option("--show-password", is_flag=True, hidden=True,
              help="Ignored: the password goes to ./<user>.password, never the terminal.")
@click.option("--yes", is_flag=True, help="Send the cluster's name without asking.")
def create_user(ctx, cluster, user_name, db_name, owner_role, reassign, show_password, yes):
    """Create a database user that can run migrations, the first time.

        operationsdo do databases user-create pgcluster1 --name app_user --db appdb

    Postgres: operations.do plans it (shape 0 / A / B and the exact statements), you confirm, it creates
    the user, runs the statements as the cluster admin and runs four probes (read, create table, alter
    table, read alembic_version). MySQL/Valkey: a plain create. The password is written to
    ./<user>.password (mode 0600) and never printed.
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    name = target.get("name")
    if reassign or show_password:
        click.echo("(--reassign / --show-password are ignored: operations.do's plan decides, and the "
                   "password goes to a file)")

    if (target.get("engine") or "pg").lower() not in POSTGRES_ENGINES:
        if ctx.obj.get("dry_run"):
            click.echo(f"[dry-run] would create user {user_name!r} on {name}")
            return
        result = dbs.add_user(target["id"], user_name) or {}
        click.echo(f"Created user {user_name!r} on {name}.")
        _save_password(user_name, result)
        return

    plan = dbs.plan_user(target["id"], name=user_name, db=db_name) or {}
    owners = plan.get("owners") or {}
    click.echo(f"{name}/{db_name}: shape {plan.get('shape')}"
               + (f" — {plan['note']}" if plan.get("note") else ""))
    if owners:
        tables = ", ".join(f"{r} ({n})" for r, n in (owners.get("tables") or {}).items()) or "none"
        click.echo(f"  owners: database {owners.get('database')}, schema {owners.get('schema')}, "
                   f"tables {tables}")
    if plan.get("owner_role"):
        click.echo(f"  owner role: {plan['owner_role']}")
    if owner_role and owner_role != plan.get("owner_role"):
        click.echo(f"  (--owner-role {owner_role} ignored: the plan picks the owner role)")
    click.echo("\n  Statements, in this order, as the cluster admin:")
    for statement in plan.get("statements") or []:
        click.echo(f"    {statement};" if not statement.startswith("--") else f"    {statement}")
    click.echo("")
    if ctx.obj.get("dry_run"):
        click.echo("[dry-run] would create the user and run these")
        return
    confirm = _confirm_cluster(target, yes, f"Create {user_name!r} and run these on {name}/{db_name}?")
    result = dbs.create_user(target["id"], user_name, db=db_name, plan_shape=plan.get("shape"),
                             confirm_name=confirm, via="cli") or {}
    click.echo(f"Created {result.get('user', user_name)!r} (shape {result.get('shape', plan.get('shape'))}, "
               f"{result.get('statements_run', '?')} statement(s) run).")
    probes = result.get("probes") or {}
    failed = []
    for probe in ("select", "create_table", "alter_table", "alembic_version"):
        if probe in probes:
            state = probes[probe]
            colour = {"pass": "green", "none": None}.get(state, "red")  # or "fail: <message>"
            click.echo(f"  probe {probe:16s} " + click.style(str(state), fg=colour))
            if state not in ("pass", "none"):
                failed.append(probe)
    _save_password(user_name, result)
    if failed:
        raise click.ClickException(f"probe(s) failed: {', '.join(failed)} — the user cannot migrate yet.")


def _save_password(user_name: str, result: dict) -> None:
    password = _password_of(result or {})
    if not password:
        click.echo("  (operations.do returned no password)")
        return
    path = _write_secret(user_name, password)
    click.echo(f"  password written to {path} (mode 0600) — operations.do shows it once.")


@_command("user-rotate")
@click.argument("cluster")
@click.argument("user_name")
@click.option("--confirm", "confirm", default=None, metavar="USER",
              help="The user's name, instead of typing it (doadmin: required).")
def rotate_user(ctx, cluster, user_name, confirm):
    """Rotate a user's password (doadmin too). The new one goes to ./<user>.password (mode 0600).

    Prints which clients connect as that user first: their rc must be updated afterwards.

        operationsdo do databases user-rotate pgcluster1 app_user
        operationsdo do databases user-rotate pgcluster1 doadmin --confirm doadmin
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    users = (dbs.users(target["id"]) or {}).get("users") or []
    user = next((u for u in users if u.get("name") == user_name), None)
    if user is None:
        raise click.ClickException(f"No user {user_name!r} on {target.get('name')}.")
    used_by = [u.get("client_name", "?") for u in user.get("used_by") or []]
    if used_by:
        click.echo(f"Connects as {user_name}: {', '.join(used_by)} — update their rc after rotating.")
    else:
        click.echo(f"No client's rc connects as {user_name} (as far as operations.do knows).")
    if confirm is not None:
        if confirm != user_name:
            raise click.ClickException(f"--confirm must be {user_name}.")
    elif user_name == "doadmin":
        raise click.ClickException("Rotating doadmin needs --confirm doadmin.")
    else:
        typed = click.prompt(f"Type the user's name ({user_name}) to rotate its password", default="",
                             show_default=False)
        if typed.strip() != user_name:
            raise click.ClickException("The name did not match: nothing changed.")
    if ctx.obj.get("dry_run"):
        click.echo(f"[dry-run] would rotate {user_name}'s password on {target.get('name')}")
        return
    result = dbs.rotate_password(target["id"], user_name, confirm=user_name,
                                 confirm_name=target.get("name"), via="cli") or {}
    click.echo(f"Rotated {user_name}'s password on {target.get('name')}.")
    _save_password(user_name, result)
    for client in result.get("used_by") or []:
        click.echo(f"  update the rc of {client.get('client_name', '?')}")


# Registered here rather than in its own group: it answers a `db` question (who is using the
# pool) even though it reaches the answer over SSH rather than through operations.do.
from operations.commands.pool_audit import pool_audit  # noqa: E402

databases_group.add_command(pool_audit)

# Local dump/verify. Same `db` noun, but these run pg_dump on the machine you are sitting at — a
# backup that only exists inside the account it is backing up is not a backup.
# NOTE: `backup <cluster>` still reads the cluster's user credentials from DigitalOcean directly
# (db_backup.source_from_cluster); `--uri` does not. Not moved yet.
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
# `list` answers "which CLUSTERS exist"; these answer "which DATABASES live inside one, and what URI
# does an app use to reach a given one". The DigitalOcean console hands you `defaultdb` as `doadmin` —
# the cluster admin, which can read and drop every other app's database. `uri` makes you name both.


def _connection(dbs, cluster_id: str) -> dict:
    return dbs.connection_info(cluster_id) or {}


@_command("databases")
@click.argument("cluster")
@click.option("--json", "as_json", is_flag=True, help="Emit the database names as JSON.")
def list_cluster_databases(ctx, cluster, as_json):
    """List the databases inside one cluster.

        operationsdo do databases dbs pgcluster1

    A managed cluster is a host, not a database — several apps share one, each with its own
    database and its own login role. Check this before `db-create` so a name is not taken twice.
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    names = [d.get("name") for d in _connection(dbs, target["id"]).get("databases") or []]
    if as_json:
        click.echo(json.dumps([{"name": n} for n in names], indent=2))
        return
    click.echo(f"{target.get('name')}  ({target.get('id')})   {target.get('engine')}\n")
    for name in sorted(n for n in names if n):
        click.echo(f"  {name}")
    click.echo(f"\n{len(names)} database(s). `operationsdo do databases connections {target.get('name')}` "
               "for how much of the connection limit is used.")


@_command("db-create")
@click.argument("cluster")
@click.argument("db_name")
@click.option("--json", "as_json", is_flag=True, help="Emit operations.do's object.")
def create_database(ctx, cluster, db_name, as_json):
    """Create a database inside an existing cluster.

        operationsdo do databases db-create pgcluster1 serveappprod

    Idempotent: a database that already exists is reported, not recreated. It adds no cost (a
    cluster bills per node) but it does share the cluster's connection limit.
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    name = target.get("name")
    existing = {d.get("name") for d in _connection(dbs, target["id"]).get("databases") or []}
    if db_name in existing:
        click.echo(f"Database {db_name!r} already exists on {name}.")
        return
    created = (dbs.create_db(target["id"], db_name) or {}).get("db") or {}
    if as_json:
        click.echo(json.dumps(created, indent=2))
        return
    click.echo(f"Created database {db_name!r} on {name}.")
    click.echo(f"\n  Next: operationsdo do databases user-create {name} --name <role> --db {db_name}")
    click.echo(f"        operationsdo do databases uri {name} --db {db_name} --user <role>")


def _scheme(engine: str | None) -> str:
    engine = (engine or "pg").lower()
    return "postgresql" if engine in POSTGRES_ENGINES else engine


@_command("uri")
@click.argument("cluster")
@click.option("--db", "db_name", required=True, help="Database to connect to.")
@click.option("--user", "db_user", required=True, help="Login role to connect as.")
@click.option("--password", default=None,
              help="The role's password. Omitted: a {PASSWORD} placeholder is left in the URI.")
@click.option("--show-password", is_flag=True,
              help="Ask operations.do for the role's password (recorded there).")
@click.option("--confirm", "confirm", default=None, metavar="USER",
              help="With --show-password for doadmin: --confirm doadmin.")
@click.option("--pool", "pool_name", default=None,
              help="Build the URI for this connection POOL instead of a direct connection.")
@click.option("--sslmode", default="require", show_default=True)
def database_uri(ctx, cluster, db_name, db_user, password, show_password, confirm, pool_name, sslmode):
    """Print the connection URI an app should use for one database.

        operationsdo do databases uri pgcluster1 --db serveappprod --user serveapp
        operationsdo do databases uri pgcluster1 --db serveappprod --user serveapp --show-password

    Built from parts rather than copied from the DigitalOcean console, which hands you `defaultdb` as
    `doadmin`. Without --password / --show-password the URI keeps a {PASSWORD} placeholder, so no shell
    history or CI log carries a live credential. --show-password asks operations.do for that one user's
    password; it records who asked. doadmin needs --confirm doadmin.
    """
    if password and show_password:
        raise click.UsageError("Give --password or --show-password, not both.")
    if show_password:
        if confirm is not None and confirm != db_user:
            raise click.ClickException(f"--confirm must be {db_user}.")
        if db_user == "doadmin" and confirm != "doadmin":
            raise click.ClickException("Showing doadmin's password needs --confirm doadmin.")
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    conn = _connection(dbs, target["id"]).get("connection") or {}
    host, port = conn.get("host"), conn.get("port")
    engine = conn.get("engine") or target.get("engine")

    if pool_name:
        pools = (dbs.pools(target["id"]) or {}).get("pools") or []
        pool = next((p for p in pools if p.get("name") == pool_name), None)
        if not pool:
            raise click.ClickException(
                f"No pool named {pool_name!r} on {target.get('name')} "
                f"(try `operationsdo do databases pools {target.get('name')}`).")
        host, port = pool.get("host") or host, pool.get("port") or port
        # A pool's URI carries the POOL NAME where the database name normally goes.
        db_name = pool_name

    if not host or not port:
        raise click.ClickException(f"Cluster {target.get('name')} exposes no connection host/port.")

    secret = password
    if show_password:
        revealed = dbs.reveal_password(target["id"], db_user, confirm=db_user, via="cli",
                                       db=None if pool_name else db_name) or {}
        secret = revealed.get("password")
        if not secret:
            raise click.ClickException("operations.do returned no password.")
    uri = f"{_scheme(engine)}://{db_user}:{secret or '{PASSWORD}'}@{host}:{port}/{db_name}?sslmode={sslmode}"
    click.echo(uri)
    if not secret:
        click.secho("\n  {PASSWORD} is a placeholder — substitute the role's real password "
                    "(or add --show-password).", err=True, fg="yellow")


@_command("grant-owner")
@click.argument("cluster")
@click.option("--db", "db_name", required=True, help="Database to hand over.")
@click.option("--user", "db_user", required=True, help="Login role that should own it.")
@click.option("--execute", is_flag=True,
              help="Run the statements as doadmin (needs --confirm doadmin). Without it, they are printed.")
@click.option("--confirm", "confirm", default=None, metavar="doadmin",
              help="--execute reads doadmin's password through operations.do: --confirm doadmin.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt when executing.")
def grant_owner(ctx, cluster, db_name, db_user, execute, confirm, yes):
    """Make a role the OWNER of a freshly created database, so migrations can run.

    `user-create` does this by itself now (shape 0, with the probes); this is for a user that
    already exists. On PG >= 15 `public` no longer grants CREATE to PUBLIC, so a new role connects
    and then fails the first CREATE TABLE with "permission denied for schema public". Only for a
    database that is empty or already the user's.

    --execute reads doadmin's password from operations.do (recorded there, --confirm doadmin) and
    runs the statements with a local psql. Without it the SQL is printed.
    """
    dbs = _ops(ctx).do.databases
    target = _cluster(dbs, cluster)
    name = target.get("name")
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
        click.echo("\nRe-run with --execute --confirm doadmin to have operationsdo run them for you.")
        return
    if confirm != "doadmin":
        raise click.ClickException("--execute reads doadmin's password: add --confirm doadmin.")
    if not yes:
        click.confirm(f"Make {db_user!r} the owner of {db_name!r} on {name}? "
                      f"Only do this for a database that is empty or already theirs.", abort=True)

    conn = _connection(dbs, target["id"]).get("connection") or {}
    admin = dbs.reveal_password(target["id"], "doadmin", confirm="doadmin", via="cli", db=db_name) or {}
    if not admin.get("password"):
        raise click.ClickException(f"operations.do returned no password for doadmin on {name}.")
    from operations.commands.db_backup import require_pg_tool  # local import: optional dependency
    import subprocess

    psql = require_pg_tool("psql")
    # Password via PGPASSWORD, never in argv — the URI would otherwise show in `ps` output.
    env = dict(os.environ, PGPASSWORD=admin["password"])
    uri = f"postgresql://doadmin@{conn.get('host')}:{conn.get('port')}/{db_name}?sslmode=require"
    args = [psql, "--dbname", uri, "-v", "ON_ERROR_STOP=1"]
    for statement in statements:
        args += ["-c", statement]
    proc = subprocess.run(args, env=env, capture_output=True, text=True, timeout=120)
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
