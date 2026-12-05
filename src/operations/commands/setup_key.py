"""`operationsdo droplet setup-key` — provision an SSH deploy key for a droplet, end to end.

Generates a per-project keypair (if absent), installs the public key into the droplet's
``/root/.ssh/authorized_keys`` (over the current auth — password or an existing key), writes
``DROPLET_SSH_KEY_PATH`` + ``DROPLET_SSH_KEY_B64`` back into the rc's target section, and verifies
key-only login works. Idempotent. Does NOT disable password auth — run ``operationsdo droplet ssh-password off``
(or ``operationsdo droplet harden ssh``) afterwards once you've confirmed key login.

The base64 makes the key transferable: it travels inside the rc / its File CI/CD variable, so CI
deploys authenticate by key with no file on disk.
"""

import base64
import re
from pathlib import Path

import click

from operations import tenancy
import paramiko

from operations.config import find_config
from operations.ssh import SSHConnection, load_private_key

SSH_KEYS = ["DROPLET_IP", "DROPLET_USER"]


def _default_key_path(config_path: Path) -> Path:
    """`devops/operationsdo/invoiceapp.operationsdorc` -> `.../keys/invoiceapp-prod.pem`."""
    name = config_path.name
    if name.endswith(".operationsdorc"):
        name = name[: -len(".operationsdorc")]
    name = name or "prod"
    return config_path.parent / "keys" / f"{name}-prod.pem"


def _resolve_key_path(kp: Path, rc_path: Path) -> Path:
    """A relative DROPLET_SSH_KEY_PATH (e.g. `devops/operationsdo/keys/x.pem`) is relative to the
    *project* that owns the rc, not to wherever `operationsdo` happens to be invoked from. Try cwd first,
    then walk up from the rc's directory and use the first location whose parent dir exists
    (2026-08-16: `--regenerate` run from another cwd wrote the new key into the wrong repo)."""
    if kp.is_absolute():
        return kp
    candidates = [Path.cwd() / kp] + [parent / kp for parent in rc_path.resolve().parents]
    for c in candidates:
        if c.exists():
            return c
    for c in candidates:
        if c.parent.exists():
            return c
    return kp


def _pub_line(key: paramiko.PKey, comment: str) -> str:
    return f"{key.get_name()} {key.get_base64()} {comment}"


def _generate_key(key_path: Path, comment: str) -> paramiko.PKey:
    key = paramiko.RSAKey.generate(4096)  # PEM ("BEGIN RSA PRIVATE KEY"); parsed by load_private_key
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key.write_private_key_file(str(key_path))
    key_path.chmod(0o600)
    key_path.with_name(key_path.name + ".pub").write_text(_pub_line(key, comment) + "\n")
    return key


def _upsert_rc_section(rc_path: Path, target: str, updates: dict) -> None:
    """Insert-or-replace ``KEY=VALUE`` pairs inside the ``[target]`` section of the rc, preserving
    comments, order, and the TOML-style ``[[nested]]`` blocks (which configparser can't round-trip)."""
    rc_path.write_text(upsert_rc_text(rc_path.read_text(), target, updates, where=str(rc_path)))


def upsert_rc_text(text: str, target: str, updates: dict, *, where: str = "the rc") -> str:
    """:func:`_upsert_rc_section` on rc text (an rc held in memory)."""
    lines = text.splitlines()
    header = f"[{target}]"
    start = next((i for i, ln in enumerate(lines) if ln.strip() == header), None)
    if start is None:
        raise click.ClickException(f"Section [{target}] not found in {where}")
    # Section runs until the next top-level `[section]` (single bracket), not `[[nested]]`.
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if re.match(r"^\[[^\[]", lines[i]):
            end = i
            break
    remaining = dict(updates)
    # Replace existing keys in place.
    for i in range(start + 1, end):
        m = re.match(r"^(\s*)([A-Za-z0-9_]+)(\s*=).*", lines[i])
        if m and m.group(2) in remaining:
            lines[i] = f"{m.group(2)}={remaining.pop(m.group(2))}"
    # Insert any still-missing keys right after the header.
    if remaining:
        ins = [f"{k}={v}" for k, v in remaining.items()]
        lines[start + 1 : start + 1] = ins
    return "\n".join(lines) + "\n"


def run(ctx, key_path: str | None = None, regenerate: bool = False) -> None:
    config = ctx.obj["config"]
    if config is None:
        raise click.UsageError("Config file not found (use -c / -t).")
    for k in SSH_KEYS:
        if not config.get(k):
            raise click.ClickException(f"Missing required config key: {k}")
    tenancy.refuse_host_owned("setup-key", config)
    dry_run = ctx.obj["dry_run"]
    target = ctx.obj.get("target", "production")
    rc_path = Path(find_config(ctx.obj.get("config_path"), target))

    kp = Path(key_path) if key_path else Path(config.get("DROPLET_SSH_KEY_PATH") or _default_key_path(rc_path))
    rc_relative_path = kp.as_posix()          # what we write back into the rc (portable, not cwd-bound)
    kp = _resolve_key_path(kp, rc_path)
    comment = f"{rc_path.stem}-{target}"

    click.echo(f"SSH key: {kp}")
    if kp.exists() and not regenerate:
        click.echo("  private key exists — reusing")
        key = paramiko.RSAKey.from_private_key_file(str(kp))
    else:
        if dry_run:
            click.echo("  [dry-run] would generate a 4096-bit RSA key")
            return
        key = _generate_key(kp, comment)
        click.echo("  generated 4096-bit RSA keypair")
    pub = _pub_line(key, comment)

    b64 = base64.b64encode(kp.read_bytes()).decode() if kp.exists() else ""

    if dry_run:
        click.echo("  [dry-run] would install pubkey on droplet, write DROPLET_SSH_KEY_PATH/_B64 to rc, verify")
        return

    # 1) install pubkey (over current auth — password or existing key)
    install = (
        "mkdir -p /root/.ssh && chmod 700 /root/.ssh && touch /root/.ssh/authorized_keys && "
        "chmod 600 /root/.ssh/authorized_keys && "
        f"(grep -qxF '{pub}' /root/.ssh/authorized_keys || echo '{pub}' >> /root/.ssh/authorized_keys) && "
        "echo installed"
    )
    with SSHConnection(host=config["DROPLET_IP"], user=config["DROPLET_USER"],
                       password=config.get("DROPLET_PASSWORD", ""),
                       pkey=load_private_key(config), verbose=ctx.obj["verbose"]) as ssh:
        tenancy.refuse_host_owned("setup-key", config, ssh)
        rc_code, out, err = ssh.run(install, stream=False)
    if "installed" not in out:
        raise click.ClickException(f"Failed to install pubkey: {err or out}")
    click.echo("  pubkey installed in /root/.ssh/authorized_keys")

    # 2) write key path + b64 into the rc target section
    rel = rc_relative_path
    _upsert_rc_section(rc_path, target, {"DROPLET_SSH_KEY_PATH": rel, "DROPLET_SSH_KEY_B64": b64})
    click.echo(f"  wrote DROPLET_SSH_KEY_PATH + DROPLET_SSH_KEY_B64 to [{target}] in {rc_path.name}")

    # 3) verify KEY-ONLY login (no password) works
    verify_key = paramiko.RSAKey.from_private_key_file(str(kp))
    with SSHConnection(host=config["DROPLET_IP"], user=config["DROPLET_USER"],
                       password="", pkey=verify_key, verbose=ctx.obj["verbose"]) as ssh:
        _, out, _ = ssh.run("echo key-auth-ok", stream=False)
    if "key-auth-ok" not in out:
        raise click.ClickException("Key installed but key-only login did NOT verify — leaving password auth on.")
    click.echo("  ✓ key-only login verified")
    click.echo("Done. Password auth is still ON (fallback). Disable later with: operationsdo -c "
               f"{rc_path} -t {target} ssh-password off   (or enable [[ssh]] + `operationsdo droplet harden ssh`).")
