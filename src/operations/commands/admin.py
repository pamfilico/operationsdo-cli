"""``operationsdo admin`` — the operator's short-lived account-wide key (break-glass), and what it is for.

Some operations.do routes accept only the owner's dashboard session or an account-wide (``*``) key: deleting
an App Platform app, for one. A terminal has neither, and a long-lived ``*`` key in an rc is exactly what an
attacker wants. So:

    operationsdo -c .operationsdorc admin token --reason "clean up old apps" -- operationsdo …
    operationsdo -c .operationsdorc admin apps delete myapp-web myapp-api --reason "moved to a droplet"

The key is minted ON the production host: the CLI SSHes to the droplet the rc names (operations.do's own rc)
and calls ``POST /internal/keys/temporary`` inside the backend container, which holds INTERNAL_API_SECRET.
Caddy answers 404 to ``/internal/*`` from outside, so being able to SSH to production IS the authorisation.
The key is ``*``, expires after ``--minutes`` (≤ 60), is audited (``api_key.temporary_minted``), and is never
printed: ``token`` hands it to one command through the environment, ``apps delete`` uses it in-process.
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import click

from operations.config import find_config, load_config
from operations.ops_api import api_for
from operations.ssh import SSHConnection, load_private_key

ROUTE = "http://localhost:5000/api/v1/internal/keys/temporary"
_MINT = r'''
import json, os, sys, urllib.request, urllib.error
secret = os.environ.get("INTERNAL_API_SECRET_CORE") or os.environ.get("INTERNAL_API_SECRET") or ""
req = urllib.request.Request("%s", data=sys.stdin.buffer.read(), method="POST",
                             headers={"Content-Type": "application/json", "X-Ops-Internal-Secret": secret})
try:
    print(urllib.request.urlopen(req, timeout=20).read().decode())
except urllib.error.HTTPError as e:
    print(e.read().decode()); sys.exit(1)
''' % ROUTE


def _config(ctx) -> dict:
    target = ctx.obj.get("target", "production")
    rc_path = Path(find_config(ctx.obj.get("config_path"), target))
    if not rc_path.exists():
        raise click.UsageError(f"No rc at {rc_path}: run from operations.do's repo or pass -c <its rc>.")
    return load_config(rc_path, target)


def _owner(config: dict, explicit: str | None) -> str:
    owner = (explicit or os.getenv("OPERATIONS_OWNER_EMAIL") or config.get("OPERATIONS_OWNER_EMAIL") or "").strip()
    if not owner:
        raise click.UsageError("Name the account owner: --owner <email> (or OPERATIONS_OWNER_EMAIL in the rc).")
    return owner


def mint(config: dict, *, owner: str, minutes: int, reason: str, container: str) -> dict:
    """SSH to the production host and mint a temporary ``*`` key there. → {key, key_prefix, expires_at}."""
    body = json.dumps({"owner_email": owner, "minutes": minutes, "reason": reason})
    ssh = SSHConnection(host=config["DROPLET_IP"], user=config.get("DROPLET_USER", "root"),
                        password=config.get("DROPLET_PASSWORD", ""), pkey=load_private_key(config))
    with ssh:
        code, out, err = ssh.run(
            f"echo {shlex.quote(body)} | docker exec -i {shlex.quote(container)} python -c {shlex.quote(_MINT)}",
            stream=False)
    try:
        payload = json.loads((out or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        raise click.ClickException(f"Minting failed on the host: {(err or out or '').strip()[-300:]}") from None
    if code != 0 or payload.get("error"):
        raise click.ClickException(f"Minting refused: {payload.get('ui_message') or payload.get('message') or payload}")
    data = payload.get("data") or {}
    if not data.get("key"):
        raise click.ClickException("The host answered without a key.")
    return data


def _announce(data: dict, reason: str) -> None:
    click.echo(f"temporary key {data['key_prefix']}… (scope *, expires {data['expires_at']}) — {reason}", err=True)


@click.group("admin")
def admin_group():
    """Break-glass: a short-lived account-wide key minted on the production host (audited, never printed)."""


_options = [
    click.option("--reason", required=True, help="What the key is for (stored in the key's name and the audit log)."),
    click.option("--minutes", type=click.IntRange(1, 60), default=15, show_default=True),
    click.option("--owner", default=None, help="Account owner's email (default: OPERATIONS_OWNER_EMAIL)."),
    click.option("--container", default="operationsdo_backend", show_default=True,
                 help="The operations.do backend container on the host."),
]


def _with_options(fn):
    for option in reversed(_options):
        fn = option(fn)
    return fn


@admin_group.command("token", context_settings={"ignore_unknown_options": True})
@_with_options
@click.argument("command", nargs=-1, type=click.UNPROCESSED, required=True)
@click.pass_context
def admin_token(ctx, reason, minutes, owner, container, command):
    """Run COMMAND with a temporary ``*`` key in OPERATIONS_API_KEY (and OPERATIONS_ADMIN_TOKEN).

    The command must take its key from the environment (an rc passed with -c wins over the environment)."""
    config = _config(ctx)
    data = mint(config, owner=_owner(config, owner), minutes=minutes, reason=reason, container=container)
    _announce(data, reason)
    env = {**os.environ, "OPERATIONS_API_KEY": data["key"], "OPERATIONS_ADMIN_TOKEN": data["key"]}
    env.setdefault("OPERATIONS_API_URL", config.get("OPERATIONS_API_URL") or "https://api.operations.do")
    sys.exit(subprocess.call(list(command), env=env))


@admin_group.group("apps")
def admin_apps():
    """App Platform apps, through operations.do (no DigitalOcean token on this machine)."""


@admin_apps.command("delete")
@_with_options
@click.argument("names", nargs=-1, required=True)
@click.option("--backup-dir", type=click.Path(file_okay=False), default=".", show_default=True,
              help="Each app's spec is written here first (a deleted app can only be recreated from its spec).")
@click.option("--allow-custom-domain", is_flag=True, help="Delete even if the app still serves a custom domain.")
@click.pass_context
def admin_apps_delete(ctx, reason, minutes, owner, container, names, backup_dir, allow_custom_domain):
    """Delete App Platform apps by NAME: spec backed up, refused while one serves a custom domain."""
    config = _config(ctx)
    data = mint(config, owner=_owner(config, owner), minutes=minutes, reason=reason, container=container)
    _announce(data, reason)
    api = api_for(config, token=data["key"])
    apps = api.get("/do/apps") or []
    apps = apps.get("apps", []) if isinstance(apps, dict) else apps

    def _name(app: dict):  # operations.do serializes the DigitalOcean shape: spec.name, id
        return app.get("name") or (app.get("spec") or {}).get("name")

    by_name = {_name(a): a for a in apps}
    missing = [n for n in names if n not in by_name]
    if missing:
        raise click.ClickException(f"operations.do knows no app named {', '.join(missing)} "
                                   f"(known: {', '.join(sorted(n for n in by_name if n))}). Sync DigitalOcean first.")
    Path(backup_dir).mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    for name in names:
        app = by_name[name]
        app_id = app.get("digitalocean_app_id") or app.get("id")
        spec = api.get(f"/do/apps/{app_id}/spec") or {}
        domains = [d.get("domain") for d in ((spec.get("spec") or spec).get("domains") or []) if d.get("domain")]
        if domains and not allow_custom_domain:
            raise click.ClickException(f"{name} still serves {', '.join(domains)}: release the domain first "
                                       "or pass --allow-custom-domain.")
        path = Path(backup_dir) / f"{name}.spec.{stamp}.json"
        path.write_text(json.dumps(spec, indent=2), encoding="utf-8")
        os.chmod(path, 0o600)
        api.delete(f"/do/apps/{app_id}")
        click.echo(f"  ✓ deleted {name} ({app_id}); spec → {path}")
