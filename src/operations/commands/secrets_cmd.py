"""`operationsdo secrets` — rotate the secrets an rc declares in its ``[rotation:…]`` sections.

    [rotation:base64url32]                        standard: the CLI generates the value
    keys  = NEXTAUTH_SECRET
    check = http:/api/auth/session=200, nolog:JWEDecryptionFailed

    [rotation:smtp2go]                            platform: operations.do generates it at SMTP2GO
    keys  = SMTP_PASSWORD, EMAIL_SERVER_PASSWORD

    operationsdo secrets list                     declared secrets and when each was last rotated
    operationsdo secrets rotate NEXTAUTH_SECRET [--incident] [--yes]
    operationsdo secrets rotate SMTP_PASSWORD --incident [--enable]
    operationsdo secrets resume                   continue a run that stopped (same value, never a new one)
    operationsdo secrets history [KEY]            the operations.do ledger for this client

A run: preflight (rc == the stored copy, keys equal, droplet reachable) → generate + stage, or the
platform call + pull → push the stored rc and the GitLab File variable (read back) → deploy like CI
(``--registry --rollout``: no teardown) → verify (each container holding a key has the new
fingerprint, plus the section's checks) → ledger ``verified``. Values are never printed: names,
lengths and 10-char sha256 fingerprints only.
"""

from __future__ import annotations

import os
from pathlib import Path

import click
import requests

from operations.commands import deploy as _deploy
from operations.commands.rotate_env import upload_rc_and_verify
from operations.config import find_config, load_config
from operations.ops_api import api_for
from operations.secrets import engine
from operations.secrets.sections import RotationError, load_sections, section_for
from operations.ssh import SSHConnection, load_private_key

WARNINGS = {
    "NEXTAUTH_SECRET": "every user is logged out; unused magic links stop working",
    "NEXTAUTH_SECRET_CORE": "every user is logged out; unused magic links stop working",
}


def _ssh(config: dict):
    return SSHConnection(host=config["DROPLET_IP"], user=config.get("DROPLET_USER", "root"),
                         password=config.get("DROPLET_PASSWORD", ""), pkey=load_private_key(config))


def _deploy_like_ci(ssh, config: dict) -> None:
    _deploy.run(ssh, config, registry_mode=True, pull_images=True, rollout_mode=True, tag="latest")


def _http_status(url: str) -> int:
    return requests.get(url, timeout=20, allow_redirects=False).status_code


def _context(ctx) -> tuple[Path, str, dict]:
    target = ctx.obj.get("target", "production")
    rc_path = Path(find_config(ctx.obj.get("config_path"), target))
    if not rc_path.exists():
        raise click.UsageError(f"No rc at {rc_path}.")
    return rc_path, target, load_config(rc_path, target)


def _deps(config: dict) -> engine.Deps:
    # The client's own key: the ledger, the stored rc and DNS are client-scoped. api_for() alone would
    # prefer OPERATIONS_GITLAB_API_KEY when the rc has both, and that key is not scoped to the client.
    token = (config.get("OPERATIONS_API_KEY") or "").strip() or None
    # SMTP2GO calls are account-wide, so they may use another key: OPERATIONS_SMTP2GO_API_KEY, or the
    # temporary one of `operationsdo admin token … -- operationsdo -c <rc> secrets rotate …`.
    wide = (os.environ.get("OPERATIONS_SMTP2GO_API_KEY") or os.environ.get("OPERATIONS_ADMIN_TOKEN")
            or config.get("OPERATIONS_SMTP2GO_API_KEY") or "").strip()
    return engine.Deps(config, api_for(config, token=token), upload_rc_and_verify, _ssh, _deploy_like_ci,
                       _http_status, smtp2go_api=api_for(config, token=wide) if wide else None)


def _fail(exc: Exception):
    raise click.ClickException(str(exc)) from None


@click.group("secrets")
def secrets_group():
    """Rotate the secrets this rc declares in [rotation:…] sections."""


@secrets_group.command("list")
@click.pass_context
def list_cmd(ctx):
    """Every declared secret, its method, and its last rotation (from the operations.do ledger)."""
    rc_path, target, config = _context(ctx)
    try:
        sections = load_sections(rc_path, target)
    except RotationError as exc:
        _fail(exc)
    if not sections:
        click.echo(f"{rc_path.name} declares no [rotation:…] sections.")
        return
    deps = _deps(config)
    for s in sections:
        runs = deps.api.get(f"/clients/{deps.client_id}/rotations", params={"key": s.keys[0], "limit": 1}) or []
        last = runs[0] if runs else None
        when = f"{last['status']} {last['created_at'][:16]}" if last else "never rotated"
        click.echo(f"[{s.name}]  {', '.join(s.keys)}  — {when}")


@secrets_group.command("rotate")
@click.argument("key")
@click.option("--incident", "reason", flag_value="incident", help="Ledger reason: incident.")
@click.option("--scheduled", "reason", flag_value="scheduled", help="Ledger reason: scheduled.")
@click.option("--enable", is_flag=True, help="smtp2go: also set the user's status to allowed.")
@click.option("--force", is_flag=True, help="Abandon another open rotation of this client (it will not resume).")
@click.option("--yes", is_flag=True, help="Do not ask.")
@click.option("--settle", "settle_s", default=60, show_default=True, help="Seconds to watch the logs after deploy.")
@click.pass_context
def rotate_cmd(ctx, key, reason, enable, force, yes, settle_s):
    """Rotate the section that declares KEY (and every key in it)."""
    rc_path, target, config = _context(ctx)
    try:
        section = section_for(load_sections(rc_path, target), key)
    except RotationError as exc:
        _fail(exc)
    warn = {WARNINGS[k] for k in section.keys if k in WARNINGS}
    if section.method == "smtp2go":
        warn.add("the old password stops working at once; mail fails until the deploy finishes")
    click.echo(f"plan: [{section.name}] {', '.join(section.keys)} in [{target}] → "
               + ("generate here" if section.method == "standard" else f"{section.method} (operations.do)")
               + " → push stored rc + GitLab variable → deploy (rollout) → verify")
    for w in sorted(warn):
        click.echo(click.style(f"  ! {w}", fg="yellow"))
    if not yes:
        click.confirm("Rotate?", abort=True)
    try:
        engine.rotate(rc_path, section, target, _deps(config), reason=reason or "manual", enable=enable,
                      settle_s=settle_s, force=force)
    except RotationError as exc:
        _fail(exc)


@secrets_group.command("resume")
@click.option("--settle", "settle_s", default=60, show_default=True)
@click.pass_context
def resume_cmd(ctx, settle_s):
    """Continue the rotation in <rc>.rotation.json from the step it stopped at."""
    rc_path, target, config = _context(ctx)
    journal = engine.load_journal(rc_path)
    if journal is None:
        raise click.ClickException("No rotation in progress (no journal next to the rc).")
    try:
        section = section_for(load_sections(rc_path, journal.target), journal.keys[0])
        engine.resume(rc_path, section, _deps(config), settle_s=settle_s)
    except RotationError as exc:
        _fail(exc)


@secrets_group.command("history")
@click.argument("key", required=False)
@click.option("--limit", default=20, show_default=True)
@click.pass_context
def history_cmd(ctx, key, limit):
    """The operations.do rotation ledger for this client (optionally only runs that touched KEY)."""
    _, _, config = _context(ctx)
    deps = _deps(config)
    params = {"limit": limit, **({"key": key} if key else {})}
    for r in deps.api.get(f"/clients/{deps.client_id}/rotations", params=params) or []:
        fp = f"{r.get('fp_old') or '?'} → {r.get('fp_new') or '?'}"
        click.echo(f"{r['created_at'][:16]}  {r['status']:10s} {r['section']:24s} {','.join(r['keys']):40s} "
                   f"{r['reason']:9s} {fp}" + (f"  ({r['error'][:80]})" if r.get("error") else ""))
