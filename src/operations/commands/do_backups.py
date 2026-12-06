"""`operationsdo do backups` — scheduled database backups, set up and read THROUGH operations.do.

operations.do already runs scheduled backups (its backup cron + worker dump a managed database to
your own storage on an interval, with retention). These commands drive that from the terminal, with
an account key that has the ``backups`` scope (``operationsdo admin token -- …`` gives one):

    operationsdo do backups add-spaces shopapp-db-backups --bucket shopapp-db-backups --region ams3 \\
        --from-rc devops/operationsdo/shopapp.operationsdorc --suffix _BACKUPS
    operationsdo do backups schedule shopappprod --db shopappdb --to shopapp-db-backups --every 24h
    operationsdo do backups run <job>          # one now
    operationsdo do backups list               # destinations, jobs, the last runs

Secrets: ``add-spaces`` reads the Spaces key pair from an rc (``SPACES_ACCESS_KEY<suffix>`` /
``SPACES_SECRET_KEY<suffix>``, written there by ``operationsdo do spaces client --create … --rc``)
and sends it to operations.do, which stores it encrypted. It is never printed and never an argument.
No DigitalOcean token is used on this machine.
"""

from __future__ import annotations

import configparser
from pathlib import Path

import click

from operations.commands.do_snapshots import do_group

INTERVALS = ("5m", "15m", "30m", "1h", "6h", "12h", "24h")


def _backups(ctx, token):
    from operations.ops_api import api_for
    return api_for(ctx.obj.get("config") or {}, token=token).sdk.do.backups


def _rc_value(rc_path: Path, section: str, name: str) -> str:
    parser = configparser.RawConfigParser()
    parser.optionxform = str
    parser.read(rc_path)
    if section == "DEFAULT":
        value = parser.defaults().get(name)
    else:
        value = parser.get(section, name, fallback=None)
    if not (value or "").strip():
        raise click.ClickException(f"{name} is not set in [{section}] of {rc_path}")
    return value.strip()


def _destination_id(backups, ref: str) -> str:
    for endpoint in backups.destinations() or []:
        if ref in (endpoint.get("id"), endpoint.get("name")):
            return endpoint["id"]
    raise click.ClickException(f"No backup destination named or with id {ref!r} (operationsdo do backups list)")


def _run_line(r: dict) -> str:
    copies = r.get("copies") or []
    where = ", ".join(f"{c.get('endpoint_name')}:{c.get('status')}" for c in copies)
    size = next((c.get("size_bytes") for c in copies if c.get("size_bytes")), None) or r.get("size_bytes")
    return (f"{r.get('started_at') or r.get('created_at')}  {r.get('status')}  {r.get('database_name') or ''}  "
            f"{f'{size / 1e6:.1f} MB' if size else ''}  {where}  {r.get('error_message') or ''}").rstrip()


def _token_option(fn):
    return click.option("--token", default=None,
                        help="operations.do key with the backups scope (default: the rc's, else the admin token).")(fn)


@do_group.group("backups")
@click.pass_context
def backups_group(ctx):
    """Scheduled database backups to your own storage, through operations.do (no DigitalOcean token)."""


@backups_group.command("list")
@_token_option
@click.option("--runs", default=5, show_default=True, help="How many recent runs to show.")
@click.pass_context
def list_backups(ctx, token, runs):
    """Destinations, jobs and the most recent runs."""
    backups = _backups(ctx, token)
    endpoints = backups.destinations() or []
    names = {e["id"]: e.get("name") for e in endpoints}
    click.echo("Destinations")
    for e in endpoints or [{}]:
        if e:
            click.echo(f"  {e['id']}  {e.get('name')}  {e.get('provider')}  "
                       f"{e.get('bucket_name') or ''}{('/' + e['prefix']) if e.get('prefix') else ''}  {e.get('region') or ''}")
        else:
            click.echo("  (none)")
    click.echo("Jobs")
    jobs = backups.jobs() or []
    for j in jobs:
        click.echo(f"  {j['id']}  {j.get('cluster_name') or j.get('database_id')}"
                   f"/{j.get('database_name') or '-'}  every {j.get('schedule_interval') or 'manual'}  "
                   f"→ {j.get('endpoint_name') or names.get(j.get('storage_endpoint_id'))}  "
                   f"next {j.get('next_run_at') or '-'}  {'on' if j.get('is_active') else 'OFF'}")
    if not jobs:
        click.echo("  (none)")
    click.echo("Recent runs")
    for r in (backups.history(limit=runs) or []):
        click.echo("  " + _run_line(r))


@backups_group.command("add-spaces")
@click.argument("name")
@click.option("--bucket", required=True, help="The Spaces bucket the dumps go to.")
@click.option("--region", default="ams3", show_default=True, help="The bucket's region.")
@click.option("--prefix", default="", help="Folder inside the bucket (e.g. shopappdb/).")
@click.option("--from-rc", "rc_path", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="rc holding the bucket's key pair (written by `do spaces client --create --rc`).")
@click.option("--section", default="DEFAULT", show_default=True)
@click.option("--suffix", default="_BACKUPS", show_default=True,
              help="Reads SPACES_ACCESS_KEY<suffix> and SPACES_SECRET_KEY<suffix>.")
@_token_option
@click.pass_context
def add_spaces(ctx, name, bucket, region, prefix, rc_path, section, suffix, token):
    """Add a DigitalOcean Spaces bucket as a backup destination (find-or-create by NAME), then test it."""
    backups = _backups(ctx, token)
    for e in backups.destinations() or []:
        if e.get("name") == name:
            click.echo(f"= destination {name} exists ({e['id']}); not changed")
            return
    body = {
        "name": name, "provider": "spaces", "bucket_name": bucket, "region": region,
        "endpoint_url": f"https://{region}.digitaloceanspaces.com", "prefix": prefix or None,
        "access_key_id": _rc_value(rc_path, section, f"SPACES_ACCESS_KEY{suffix}"),
        "secret_access_key": _rc_value(rc_path, section, f"SPACES_SECRET_KEY{suffix}"),
    }
    endpoint_id = (backups.add_destination(body) or {})["id"]
    click.echo(click.style("✓ ", fg="green") + f"destination {name} → spaces {bucket} ({region}) id {endpoint_id} "
               "(key stored encrypted in operations.do, not shown)")
    result = backups.test_destination(endpoint_id) or {}
    ok = result.get("ok", result.get("success", True))
    click.echo((click.style("✓ ", fg="green") if ok else click.style("✗ ", fg="red")) +
               f"test write: {result.get('message') or ('ok' if ok else result)}")
    if not ok:
        ctx.exit(1)


@backups_group.command("schedule")
@click.argument("cluster")
@click.option("--db", "database", required=True, help="The database inside the cluster (e.g. shopappdb).")
@click.option("--to", "destinations", multiple=True, required=True,
              help="Destination name or id; repeat to mirror (the first is the primary).")
@click.option("--every", type=click.Choice(INTERVALS), default="24h", show_default=True)
@click.option("--daily", default=7, show_default=True, help="Daily backups kept.")
@click.option("--weekly", default=4, show_default=True, help="Weekly backups kept.")
@click.option("--monthly", default=3, show_default=True, help="Monthly backups kept.")
@click.option("--keep-last", default=3, show_default=True, help="Always keep at least this many.")
@click.option("--encrypt", is_flag=True, help="Encrypt each dump before upload.")
@_token_option
@click.pass_context
def schedule(ctx, cluster, database, destinations, every, daily, weekly, monthly, keep_last, encrypt, token):
    """Back up DATABASE of CLUSTER (its name or DigitalOcean id) on a schedule (find-or-create)."""
    backups = _backups(ctx, token)
    ids = [_destination_id(backups, d) for d in destinations]
    for j in backups.jobs() or []:
        if j.get("database_name") == database and str(j.get("storage_endpoint_id")) == ids[0] \
                and cluster in (j.get("cluster_name"), j.get("database_id")):
            click.echo(f"= job exists for {cluster}/{database} → {destinations[0]} ({j['id']}, every "
                       f"{j.get('schedule_interval')}); not changed")
            return
    data = backups.create_job({
        "database_id": cluster, "database_name": database, "storage_endpoint_ids": ids,
        "schedule_interval": every, "retention_daily": daily, "retention_weekly": weekly,
        "retention_monthly": monthly, "keep_last": keep_last, "encryption_enabled": encrypt,
    }) or {}
    click.echo(click.style("✓ ", fg="green") + f"job {data.get('id')}: {cluster}/{database} every {every} → "
               f"{', '.join(destinations)} (keep {daily} daily, {weekly} weekly, {monthly} monthly)")


@backups_group.command("run")
@click.argument("job_id")
@_token_option
@click.pass_context
def run_now(ctx, job_id, token):
    """Queue one backup of JOB_ID now (`operationsdo do backups list` shows the result)."""
    data = _backups(ctx, token).run(job_id) or {}
    click.echo(click.style("✓ ", fg="green") + (data.get("message") or "queued"))


@backups_group.command("history")
@click.argument("job_id", required=False)
@click.option("--limit", default=20, show_default=True)
@_token_option
@click.pass_context
def history(ctx, job_id, limit, token):
    """Past runs, newest first."""
    for r in _backups(ctx, token).history(job_id=job_id, limit=limit) or []:
        click.echo(_run_line(r))
