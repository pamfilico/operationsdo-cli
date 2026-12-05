"""Shared hosts: several repos, each with its own rc and deploy, on ONE droplet.

The box belongs to a HOST (a suite's droplet, set up by ``operationsdo host apply``); each repo
deploying onto it is a TENANT. A tenant rc says ``HOST=<host>``. The box also guards itself:
``host apply`` writes ``/etc/ops/host.json``, and every command that could hurt a neighbour checks
it after connecting — so an rc that forgets ``HOST=`` is still refused.

What changes for a tenant (everything else is the normal single-app path):

* mutating steps run under one host-wide lock (``flock`` on ``/var/lock/ops.lock``);
* registry logins go to the tenant's own ``DOCKER_CONFIG`` (``<DEPLOY_PATH>/.docker``), so one
  repo's credential never overwrites another's;
* disk reclaim removes only this tenant's own image tags (never volumes, never ``prune -a``);
* no all-container sweep, no full cleanup;
* host-owned commands (harden, setup-key, ssh-password, block-ip) are refused: the host does them;
* the edge is the host's Caddy: the tenant's ``EDGE_SITE`` is installed as
  ``/srv/edge/sites/<slug>.caddy``, validated, reloaded, and restored if anything fails.

Every name a tenant owns on the box carries its slug (the basename of ``DEPLOY_PATH``):
``/opt/<slug>``, ``/srv/edge/sites/<slug>.caddy``, the ``ops-tenant:<slug>`` authorized_keys line.
"""

from __future__ import annotations

import json
import re
import shlex

import click

HOST_JSON = "/etc/ops/host.json"
LOCK_FILE = "/var/lock/ops.lock"
EDGE_SITES_DIR = "/srv/edge/sites"
EDGE_CONTAINER = "edge"
EDGE_CADDYFILE = "/etc/caddy/Caddyfile"
#: Seconds to wait for another tenant's step to finish before giving up.
DEFAULT_LOCK_WAIT = 900

KEY_TAG_HOST = "ops-host"
KEY_TAG_BREAKGLASS = "ops-breakglass"
KEY_TAG_TENANT = "ops-tenant:"

_SLUG = re.compile(r"^[a-z0-9][a-z0-9_-]{0,62}$")

#: Commands a tenant may never run: they change the whole box.
HOST_OWNED = {
    "harden": "hardening (ufw, sshd, fail2ban, updates) is one profile for the whole box",
    "setup-key": "authorized_keys belongs to the host; tenants get a tagged line from `host tenant add`",
    "ssh-password": "sshd settings belong to the host",
    "block-ip": "the firewall belongs to the host",
    "cleanup": "a full cleanup removes every tenant's containers, images and volumes",
    "scan --kill": "the scan sees every tenant's containers; stopping one is the host's call",
}


# ── identity ─────────────────────────────────────────────────────────────────
def rc_host(config) -> str:
    """The host this rc deploys onto, or '' for a single-app droplet."""
    return str(config.get("HOST") or "").strip()


def slug(config) -> str:
    """This tenant's name on the box: the basename of ``DEPLOY_PATH`` (``/opt/landingpage``)."""
    path = str(config.get("DEPLOY_PATH") or "").rstrip("/")
    name = path.rsplit("/", 1)[-1]
    if not _SLUG.match(name):
        raise click.ClickException(
            f"DEPLOY_PATH={path!r}: a tenant's deploy dir must be /opt/<slug> with a slug of "
            "lowercase letters, digits, '-' or '_'"
        )
    return name


# ── the box's own view ───────────────────────────────────────────────────────
def box_profile(ssh) -> dict | None:
    """``/etc/ops/host.json`` from the box, or ``None`` when the box is not a shared host.

    Cached on the connection: one read per command.
    """
    cached = getattr(ssh, "_ops_host_profile", "unset")
    if cached != "unset":
        return cached
    code, out, _ = ssh.run(f"cat {HOST_JSON} 2>/dev/null || true", stream=False)
    profile = None
    text = (out or "").strip()
    if text:
        try:
            profile = json.loads(text)
        except ValueError:
            # Unreadable is NOT "not shared": refuse the dangerous paths rather than guess.
            profile = {"host": "?", "unreadable": True}
    try:
        ssh._ops_host_profile = profile
    except AttributeError:
        pass
    return profile


def is_shared(ssh, config) -> bool:
    """True when this deploy must behave as a tenant: the rc says so, or the box does."""
    if rc_host(config):
        return True
    return box_profile(ssh) is not None if ssh is not None else False


def refuse_host_owned(what: str, config, ssh=None) -> None:
    """Raise if ``what`` (a HOST_OWNED key) is being run against a shared host.

    Checks the rc first (no connection needed), then the box when ``ssh`` is given.
    """
    host = rc_host(config)
    if not host and ssh is not None:
        profile = box_profile(ssh)
        if profile is not None:
            host = str(profile.get("host") or "?")
    if host:
        why = HOST_OWNED.get(what, "it changes the whole box")
        raise click.ClickException(
            f"`{what}` is refused on the shared host '{host}': {why}. "
            f"Run it for the box with `operationsdo host apply {host}`."
        )


# ── remote command shapes ────────────────────────────────────────────────────
def lock_wait(config) -> int:
    try:
        return max(30, int(str(config.get("OPS_LOCK_WAIT") or DEFAULT_LOCK_WAIT)))
    except ValueError:
        return DEFAULT_LOCK_WAIT


def locked(cmd: str, config) -> str:
    """Wrap a remote shell command in the host-wide lock."""
    return (f"mkdir -p {LOCK_FILE.rsplit('/', 1)[0]} && "
            f"flock -w {lock_wait(config)} {LOCK_FILE} sh -c {shlex.quote(cmd)}")


def docker_config_dir(config) -> str:
    return f"{str(config['DEPLOY_PATH']).rstrip('/')}/.docker"


def docker_env(config) -> str:
    """``DOCKER_CONFIG=…`` prefix for a tenant's docker commands (login + pull), '' otherwise."""
    return f"DOCKER_CONFIG={docker_config_dir(config)} " if rc_host(config) else ""


def prune_own_images_cmd(config, keep: list[str]) -> str | None:
    """Remove this tenant's image tags except ``keep``; ``None`` when it cannot tell which are its own.

    Only images under ``REGISTRY_IMAGE/`` (the tenant's registry path) are candidates, and plain
    ``docker rmi`` (no ``-f``) refuses anything a container still uses.
    """
    repo = str(config.get("REGISTRY_IMAGE") or "").strip().rstrip("/")
    if not repo:
        return None
    keep_re = "|".join(re.escape(k) for k in keep if k) or "^$"
    return (
        "docker images --format '{{.Repository}}:{{.Tag}}' "
        f"| grep -E {shlex.quote('^' + re.escape(repo) + '/')} "
        f"| grep -vE {shlex.quote(':(' + keep_re + ')$')} "
        "| xargs -r docker rmi >/dev/null 2>&1; true"
    )


def edge_install_cmd(config) -> str | None:
    """Install this tenant's ``EDGE_SITE`` into the host edge, validate, reload; restore on failure.

    Prints ``EDGE_OK`` or ``EDGE_RESTORED`` so the caller can tell which happened.
    """
    site = str(config.get("EDGE_SITE") or "").strip()
    if not site:
        return None
    name = slug(config)
    src = f"{str(config['DEPLOY_PATH']).rstrip('/')}/{site}"
    dst = f"{EDGE_SITES_DIR}/{name}.caddy"
    caddy = f"docker exec {EDGE_CONTAINER} caddy"
    cfg = f"--config {EDGE_CADDYFILE} --adapter caddyfile"
    return (
        f"test -f {shlex.quote(src)} || {{ echo 'EDGE_SITE missing: {src}'; exit 3; }}; "
        f"if [ -f {dst} ]; then cp -p {dst} {dst}.prev; else rm -f {dst}.prev; fi; "
        f"install -m 644 {shlex.quote(src)} {dst}; "
        f"if {caddy} validate {cfg} >/dev/null 2>&1 && {caddy} reload {cfg} >/dev/null 2>&1; "
        f"then rm -f {dst}.prev; echo EDGE_OK; "
        f"else if [ -f {dst}.prev ]; then mv {dst}.prev {dst}; else rm -f {dst}; fi; "
        f"{caddy} reload {cfg} >/dev/null 2>&1; echo EDGE_RESTORED; fi"
    )


# ── authorized_keys: one tagged line per owner ───────────────────────────────
AUTHORIZED_KEYS = "/root/.ssh/authorized_keys"


def tenant_tag(name: str) -> str:
    return f"{KEY_TAG_TENANT}{name}"


def new_keypair(comment: str) -> tuple[str, str]:
    """A fresh ed25519 pair: (OpenSSH private key text, ``ssh-ed25519 AAAA… <comment>``)."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    key = Ed25519PrivateKey.generate()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                serialization.NoEncryption()).decode()
    public = key.public_key().public_bytes(serialization.Encoding.OpenSSH,
                                           serialization.PublicFormat.OpenSSH).decode()
    return private, f"{public} {comment}"


def set_tagged_key_cmd(tag: str, public_line: str | None) -> str:
    """Replace (or with ``None`` remove) the authorized_keys line whose LAST field is ``tag``.

    Every other line is kept byte for byte: the host's, break-glass, the neighbours'. Atomic
    (write + mv); prints ``KEY_OK``. Callers wrap it in :func:`locked`.
    """
    f = AUTHORIZED_KEYS
    add = f"printf '%s\\n' {shlex.quote(public_line)} >> {f}.new; " if public_line else ""
    return (
        f"install -d -m 700 /root/.ssh && touch {f} && "
        f"awk -v t={shlex.quote(tag)} '$NF != t' {f} > {f}.new && {add}"
        f"chmod 600 {f}.new && mv {f}.new {f} && echo KEY_OK"
    )
