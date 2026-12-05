"""`operationsdo droplet rotate-key` — rotate the droplet's SSH deploy key end-to-end and REVOKE the old one.

WHY THIS EXISTS (2026-08-16 ads.example incident)
-------------------------------------------------
The deploy key travels inside the rc as `DROPLET_SSH_KEY_B64` so CI can SSH to the droplet. During
the incident that whole rc had been mounted (via a careless `env_file:`) into a web-facing
container, so the private key had to be treated as burned. `operationsdo droplet setup-key --regenerate` alone is
NOT a rotation: it *adds* the new public key to `/root/.ssh/authorized_keys` and leaves the old one
authorised forever, and it does not push the new rc to GitLab — so the next CI deploy would fail
(new key on the box, old key in CI) or, worse, the leaked key would keep working. Doing it by hand
also bit us once (relative key path resolved against the wrong cwd → new key written into another
repo). This command is the whole procedure, in the safe order:

  1. `setup-key --regenerate`  → new 4096-bit RSA keypair at DROPLET_SSH_KEY_PATH, pubkey appended
     to authorized_keys over the CURRENT auth, `DROPLET_SSH_KEY_PATH/_B64` rewritten in the rc,
     key-only login VERIFIED with the new key (setup-key raises if not).
  2. revoke: every other line in `/root/.ssh/authorized_keys` is removed (printed first) —
     `--keep-others` to skip if the box also carries a human's personal key you want to keep.
  3. sanity: log in again with the new key; count keys on the box; show fingerprints.
  4. upload the rc as the File CI variable and assert the remote copy is identical (so CI deploys
     with the NEW key immediately).

    operationsdo -c <rc> -t production rotate-key            # full rotation
    operationsdo -c <rc> -t production rotate-key --keep-others --no-upload
    operationsdo --dry-run ... rotate-key                    # preview

WHEN TO USE IT
--------------
  Any time the rc (or the .pem) may have been exposed: leaked container env, laptop loss, a CI
  log that printed the B64, an ex-collaborator. Cheap enough to do on a schedule too.
"""

from __future__ import annotations

from pathlib import Path

import click
import paramiko

import base64
import io

from operations import tenancy
from operations.commands import setup_key as _setup_key
from operations.commands.rotate_env import upload_rc_and_verify
from operations.config import find_config, load_config
from operations.ssh import SSHConnection, load_private_key


def run(ctx, keep_others: bool = False, upload: bool = True) -> None:
    config = ctx.obj.get("config")
    if config is None:
        raise click.UsageError("Config file not found (use -c / -t).")
    target = ctx.obj.get("target", "production")
    rc_path = Path(find_config(ctx.obj.get("config_path"), target))
    dry = ctx.obj["dry_run"]

    if tenancy.rc_host(config):
        _rotate_tenant(ctx, config, rc_path, target, upload=upload)
        return

    click.echo("rotate-key: step 1/4 — generate + install + verify new key (setup-key --regenerate)")
    _setup_key.run(ctx, key_path=None, regenerate=True)
    if dry:
        click.echo("  [dry-run] would then revoke other authorized_keys entries and upload the rc to CI")
        return

    fresh = load_config(rc_path, target)
    kp = _setup_key._resolve_key_path(Path(fresh["DROPLET_SSH_KEY_PATH"]), rc_path)
    new_key = paramiko.RSAKey.from_private_key_file(str(kp))
    new_b64 = new_key.get_base64()

    with SSHConnection(host=fresh["DROPLET_IP"], user=fresh["DROPLET_USER"], password="",
                       pkey=new_key, verbose=ctx.obj["verbose"]) as ssh:
        _, before, _ = ssh.run("cat /root/.ssh/authorized_keys", stream=False)
        others = [ln for ln in before.splitlines() if ln.strip() and new_b64 not in ln]
        click.echo(f"rotate-key: step 2/4 — revoke old keys ({len(others)} other line(s))")
        for ln in others:
            parts = ln.split()
            click.echo(f"    - {parts[0] if parts else '?'} …{(parts[1][-12:] if len(parts) > 1 else '')} {' '.join(parts[2:])}")
        if others and not keep_others:
            keep = "\n".join(ln for ln in before.splitlines() if new_b64 in ln) + "\n"
            ssh.upload_bytes(keep.encode(), "/root/.ssh/authorized_keys.new")
            _, out, err = ssh.run("mv /root/.ssh/authorized_keys.new /root/.ssh/authorized_keys && "
                                  "chmod 600 /root/.ssh/authorized_keys && chown root:root /root/.ssh/authorized_keys && echo revoked",
                                  stream=False)
            if "revoked" not in out:
                raise click.ClickException(f"Failed to rewrite authorized_keys: {err or out}")
            click.echo("  ✓ old keys removed")
        elif others:
            click.echo("  --keep-others: leaving them in place")

    click.echo("rotate-key: step 3/4 — sanity login with the new key")
    with SSHConnection(host=fresh["DROPLET_IP"], user=fresh["DROPLET_USER"], password="",
                       pkey=new_key, verbose=ctx.obj["verbose"]) as ssh:
        _, out, _ = ssh.run("ssh-keygen -lf /root/.ssh/authorized_keys; wc -l < /root/.ssh/authorized_keys", stream=False)
    for ln in out.strip().splitlines():
        click.echo(f"    {ln}")

    if not upload:
        click.echo("  --no-upload: CI still holds the OLD key — the next CI deploy will FAIL to SSH. Run `operationsdo gitlab upsert-var`.")
        return
    click.echo("rotate-key: step 4/4 — upload rc to GitLab (File CI variable) + verify")
    upload_rc_and_verify(rc_path, fresh, dry_run=False)
    click.echo("Done. Old key is no longer authorised on the droplet; CI deploys with the new one.")


def _rotate_tenant(ctx, config, rc_path: Path, target: str, *, upload: bool) -> None:
    """A tenant of a shared host replaces ONLY its own ``ops-tenant:<slug>`` line.

    The other lines (the host's, break-glass, every neighbour's) are the host's to manage, so
    ``--keep-others`` does not apply. The new key lives only in the rc (``DROPLET_SSH_KEY_B64``) and
    the GitLab File variable — no .pem on disk.
    """
    name = tenancy.slug(config)
    tag = tenancy.tenant_tag(name)
    current = load_private_key(config)
    if current is None:
        raise click.ClickException("No DROPLET_SSH_KEY_B64 in the rc: a tenant authenticates with its own key. "
                                   f"Ask the host for one: `operationsdo host tenant add {tenancy.rc_host(config)} --rc {rc_path}`.")
    if ctx.obj["dry_run"]:
        click.echo(f"  [dry-run] would replace the '{tag}' line on {config['DROPLET_IP']}, write the new key "
                   "into the rc and upload it")
        return
    private, public = tenancy.new_keypair(tag)
    new_key = paramiko.Ed25519Key.from_private_key(io.StringIO(private))
    click.echo(f"rotate-key (tenant {name}): step 1/3 — replace our own line, leave every other line alone")
    with SSHConnection(host=config["DROPLET_IP"], user=config["DROPLET_USER"], password="",
                       pkey=current, verbose=ctx.obj["verbose"]) as ssh:
        _, out, err = ssh.run(tenancy.locked(tenancy.set_tagged_key_cmd(tag, public), config), stream=False)
    if "KEY_OK" not in (out or ""):
        raise click.ClickException(f"Failed to update authorized_keys: {(err or out).strip()}")
    click.echo("rotate-key: step 2/3 — log in with the new key")
    with SSHConnection(host=config["DROPLET_IP"], user=config["DROPLET_USER"], password="",
                       pkey=new_key, verbose=ctx.obj["verbose"]) as ssh:
        _, out, _ = ssh.run("echo key-auth-ok", stream=False)
    if "key-auth-ok" not in (out or ""):
        raise click.ClickException("The new key did NOT log in. The old one is gone from the box: use the host "
                                   f"(`operationsdo host tenant add {tenancy.rc_host(config)} --rc {rc_path}`) to reissue.")
    _setup_key._upsert_rc_section(rc_path, target, {
        "DROPLET_SSH_KEY_B64": base64.b64encode(private.encode()).decode()})
    click.echo(f"  ✓ new key verified and written to [{target}] in {rc_path.name}")
    if not upload:
        click.echo("  --no-upload: CI still holds the OLD key — run `operationsdo gitlab upsert-var` before the next deploy.")
        return
    click.echo("rotate-key: step 3/3 — upload rc to GitLab (File CI variable) + verify")
    upload_rc_and_verify(rc_path, load_config(rc_path, target), dry_run=False)
