"""`operationsdo host` — one droplet shared by several repos (tenants), owned by a suite client.

    operationsdo host create  pamfilico --droplet-name pamfilico-1 --size s-1vcpu-2gb
    operationsdo host apply   pamfilico            # diff against the standard profile
    operationsdo host apply   pamfilico --yes      # reconcile the drift
    operationsdo host tenant add pamfilico --rc devops/operationsdo/landingpage.operationsdorc
    operationsdo host tenant rm  pamfilico landingpage
    operationsdo host status  pamfilico
    operationsdo host break-glass pamfilico --rotate --out ~/Programming/operationsdo/keys

The HOST is a suite client in operations.do (``pamfilico``); its stored rc is the host rc: the
droplet's address, the host's own SSH key (``ops-host``), and a ``[host]`` section with the profile
settings and the PUBLIC half of the break-glass key. The host rc is read into memory and written
back to operations.do (encrypted under that client's data key) — it is never written to disk here,
except as an emergency copy when operations.do cannot take it.

Each TENANT keeps its own repo, rc, CI and compose project; ``tenant add`` gives it its own SSH
key line (``ops-tenant:<slug>``), ``/opt/<slug>``, and writes ``HOST=`` + the address + the key into
its rc. From then on the tenant deploys with the normal ``ops deploy --registry --rollout``, which
behaves tenant-safe (operations/tenancy.py).

The BREAK-GLASS key is the way in when operations.do or CI is gone: its private half lives only
where ``--out`` puts it (your vault); operations.do and the box keep only its public half and
fingerprint.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import shlex
import time
from pathlib import Path

import click
import paramiko
import requests

from operations import host_profile, tenancy
from operations.commands import setup as _setup
from operations.commands.client_sync import _announce_target, _api_base, _headers
from operations.commands.setup_key import upsert_rc_text
from operations.config import load_config, parse_config_text
from operations.ops_api import api_for
from operations.ssh import SSHConnection, load_private_key

BREAKGLASS_DIR_ENV = "OPERATIONSDO_BREAKGLASS_DIR"
DEFAULT_BREAKGLASS_DIR = "~/.operationsdo/breakglass"


# ── the host rc (stored in operations.do under the owning client) ────────────
class HostRc:
    """The host rc in memory, plus where it came from and how to save it back."""

    def __init__(self, name: str, text: str, *, path: Path | None, client_id: str | None,
                 base: str | None, headers: dict | None):
        self.name, self.text, self.path = name, text, path
        self.client_id, self.base, self.headers = client_id, base, headers

    @property
    def cfg(self) -> dict:
        cfg = parse_config_text(self.text, "production")
        cfg.update(parse_config_text(self.text, "host"))
        cfg.setdefault("HOST_NAME", self.name)
        cfg.setdefault("DROPLET_USER", "root")
        return cfg

    def set(self, section: str, updates: dict) -> None:
        self.text = upsert_rc_text(self.text, section, updates, where=f"the host rc of {self.name}")

    def save(self, *, emergency_dir: Path | None = None) -> None:
        if self.path is not None:
            self.path.write_text(self.text)
            self.path.chmod(0o600)
            click.echo(f"  host rc written to {self.path}")
            return
        try:
            _post(self.base, f"/user/clients/{self.client_id}/sync", self.headers,
                  {"rc_text": self.text, "target": "production", "rc_source": f"operationsdo host ({self.name})",
                   "remember_source": False})
            click.echo(f"  host rc stored in operations.do (client {self.name}, encrypted)")
        except click.ClickException as exc:
            where = (emergency_dir or _breakglass_dir(None)) / f"{self.name}.host.operationsdorc"
            where.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            where.write_text(self.text)
            where.chmod(0o600)
            raise click.ClickException(
                f"operations.do did not take the host rc ({exc.message}). It holds the host's only SSH "
                f"key, so it was written to {where} (mode 600). Store it with "
                f"`operationsdo client push {self.name} --rc {where} --yes`, then delete the file.")


def _post(base, path, headers, payload):
    try:
        resp = requests.post(f"{base}{path}", headers=headers, data=json.dumps(payload), timeout=60)
    except requests.RequestException as exc:
        raise click.ClickException(f"Could not reach operations.do: {exc}") from exc
    body = {}
    try:
        body = resp.json()
    except ValueError:
        pass
    if resp.status_code >= 400 or body.get("error"):
        raise click.ClickException(f"operations.do ({resp.status_code}): "
                                   f"{body.get('ui_message') or body.get('message') or resp.text[:200]}")
    return body.get("data")


def _client(base, headers, slug: str) -> dict:
    try:
        resp = requests.get(f"{base}/user/clients", headers=headers, timeout=60)
    except requests.RequestException as exc:
        raise click.ClickException(f"Could not reach operations.do: {exc}") from exc
    if resp.status_code >= 400:
        raise click.ClickException(f"operations.do ({resp.status_code}) listing clients: {resp.text[:200]}")
    clients = (resp.json() or {}).get("data") or []
    found = next((c for c in clients if c.get("slug") == slug), None)
    if found is None:
        raise click.ClickException(f"No client {slug!r} on operations.do: a host is owned by a suite client.")
    return found


def load_host(ctx, name: str, rc_path: Path | None, token: str | None, *, missing_ok=False) -> HostRc | None:
    """The host rc: ``--host-rc`` when given (a local file), else pulled from client ``name``."""
    if rc_path is not None:
        if not rc_path.is_file():
            if missing_ok:
                return None
            raise click.ClickException(f"No host rc at {rc_path}")
        return HostRc(name, rc_path.read_text(), path=rc_path, client_id=None, base=None, headers=None)
    config = (ctx.obj or {}).get("config") or {}
    base = _api_base(config, None)
    _announce_target(base)
    headers = _headers({}, token)   # never the tenant rc's client-scoped key: the HOST client's
    client = _client(base, headers, name)
    try:
        resp = requests.post(f"{base}/user/clients/{client['id']}/rc", headers=headers, data="{}", timeout=60)
    except requests.RequestException as exc:
        raise click.ClickException(f"Could not reach operations.do: {exc}") from exc
    if resp.status_code == 404:
        if missing_ok:
            return HostRc(name, "", path=None, client_id=client["id"], base=base, headers=headers)
        raise click.ClickException(f"Client {name!r} has no stored rc: it is not a host yet (`operationsdo host create`).")
    if resp.status_code >= 400:
        raise click.ClickException(f"operations.do ({resp.status_code}) reading the host rc: {resp.text[:200]}")
    text = ((resp.json() or {}).get("data") or {}).get("rc_text") or ""
    return HostRc(name, text, path=None, client_id=client["id"], base=base, headers=headers)


def _require_host(h: HostRc) -> dict:
    cfg = h.cfg
    missing = [k for k in ("DROPLET_IP", "DROPLET_SSH_KEY_B64", "HOST_PUBLIC_KEY", "BREAKGLASS_PUBLIC_KEY")
               if not (cfg.get(k) or "").strip()]
    if "[host]" not in h.text or missing:
        raise click.ClickException(f"The rc of {h.name!r} is not a host rc (missing: {', '.join(missing) or '[host]'}).")
    return cfg


def _ssh(cfg, ctx, pkey=None) -> SSHConnection:
    return SSHConnection(host=cfg["DROPLET_IP"], user=cfg.get("DROPLET_USER", "root"), password="",
                         pkey=pkey or load_private_key(cfg), verbose=(ctx.obj or {}).get("verbose", False))


# ── keys ─────────────────────────────────────────────────────────────────────
def fingerprint(public_line: str) -> str:
    blob = base64.b64decode(public_line.split()[1])
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def _breakglass_dir(out: str | None) -> Path:
    return Path(out or os.environ.get(BREAKGLASS_DIR_ENV) or DEFAULT_BREAKGLASS_DIR).expanduser()


def _write_breakglass(name: str, private: str, public: str, out: str | None) -> Path:
    d = _breakglass_dir(out)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    d.chmod(0o700)
    key = d / f"{name}-breakglass"
    key.write_text(private)
    key.chmod(0o600)
    (d / f"{name}-breakglass.pub").write_text(public + "\n")
    return key


def _b64(private: str) -> str:
    return base64.b64encode(private.encode()).decode()


# ── the group ────────────────────────────────────────────────────────────────
@click.group("host")
def host_group():
    """A shared droplet: several repos (tenants), one hardened profile, one edge."""


_host_rc_opt = click.option("--host-rc", "host_rc", type=click.Path(path_type=Path), default=None,
                            help="Use a local host rc file instead of the one stored in operations.do.")
_token_opt = click.option("--token", default=None,
                          help="operations.do credential with read/write on the host's client "
                               "(default: OPERATIONS_ADMIN_TOKEN from `operationsdo admin token -- …`).")


@host_group.command("create")
@click.argument("name")
@click.option("--droplet-name", required=True, help="The droplet's name, e.g. pamfilico-1.")
@click.option("--size", default="s-1vcpu-2gb", show_default=True)
@click.option("--region", default="fra1", show_default=True)
@click.option("--image", default="ubuntu-24-04-x64", show_default=True)
@click.option("--acme-email", default="", help="Let's Encrypt account email for the edge (optional).")
@click.option("--out", default=None, help=f"Where the break-glass private key goes (default ${BREAKGLASS_DIR_ENV} "
                                            f"or {DEFAULT_BREAKGLASS_DIR}).")
@click.option("--yes", is_flag=True, help="Skip the cost confirmation.")
@_host_rc_opt
@_token_opt
@click.pass_context
def create(ctx, name, droplet_name, size, region, image, acme_email, out, yes, host_rc, token):
    """Create the host droplet (THIS STARTS A RECURRING BILL) and its host rc.

    Through operations.do only. Generates the host key (registered for the droplet) and the
    break-glass key (private half written to --out, never sent anywhere), then stores the host rc
    under client NAME. Next: `operationsdo host apply NAME --yes`.
    """
    h = load_host(ctx, name, host_rc, token, missing_ok=True)
    if h is not None and h.text.strip():
        raise click.ClickException(
            f"Client {name!r} already has a stored rc{' (a host)' if '[host]' in h.text else ''}. "
            "Refusing to overwrite it: a host needs its own suite client.")
    api = api_for({}, token=token or (os.environ.get("OPERATIONS_ADMIN_TOKEN") or "").strip() or None)
    sdk = api.sdk
    price = next((s.get("monthly_usd") or s.get("price_monthly") for s in sdk.machines.sizes(region=region)
                  if s.get("slug") == size), None)
    if not yes:
        click.confirm(f"Create droplet {droplet_name!r} ({size}, {region}) at "
                      f"{f'${price:.2f}/month' if price else 'its monthly price'} for host {name!r}?", abort=True)

    host_priv, host_pub = tenancy.new_keypair(tenancy.KEY_TAG_HOST)
    bg_priv, bg_pub = tenancy.new_keypair(tenancy.KEY_TAG_BREAKGLASS)
    bg_path = _write_breakglass(name, bg_priv, bg_pub, out)
    click.echo(f"  break-glass private key → {bg_path} (mode 600). Copy it to your vault; it is not stored anywhere else.")

    key = sdk.keys.find_by_name(f"{droplet_name}-ops-host") or sdk.keys.create(f"{droplet_name}-ops-host", host_pub)
    machine = sdk.machines.create(droplet_name, size=size, region=region, image=image,
                                  key_ids=[key["id"]], tags=["ops-host", f"ops-owner-{name}"])
    click.echo(f"  droplet {droplet_name} (id {machine.get('id')}) created; waiting for its address…")
    machine = sdk.machines.wait_until_active(machine["id"], timeout=600)
    ip = machine.get("ip")

    text = (
        f"# Host rc of {name} — the shared droplet {droplet_name}. Managed by `operationsdo host`.\n"
        "# Holds the host's SSH key: lives in operations.do (encrypted), never in a repo.\n"
        "[DEFAULT]\nRC_VERSION=0.2\nDEPLOYMENT=droplet\n"
        f"OPERATIONS_CLIENT_ID={name}\n\n"
        "[production]\n"
        f"DROPLET_IP={ip}\nDROPLET_USER=root\nDROPLET_ID={machine.get('id')}\n"
        f"DROPLET_SSH_KEY_B64={_b64(host_priv)}\n\n"
        "[host]\n"
        f"HOST_NAME={name}\nDROPLET_NAME={droplet_name}\nSIZE={size}\nREGION={region}\nSWAP=2G\n"
        f"EDGE_IMAGE={host_profile.EDGE_IMAGE_DEFAULT}\nACME_EMAIL={acme_email}\n"
        f"HOST_PUBLIC_KEY={host_pub}\nBREAKGLASS_PUBLIC_KEY={bg_pub}\n"
        f"BREAKGLASS_FINGERPRINT={fingerprint(bg_pub)}\n"
    )
    if h is None:   # --host-rc pointed at a file that does not exist yet
        h = HostRc(name, text, path=host_rc, client_id=None, base=None, headers=None)
    h.text = text
    h.save(emergency_dir=bg_path.parent)
    click.echo(click.style("✓ ", fg="green") + f"host {name}: {droplet_name} at {ip}")
    click.echo(f"Next: operationsdo host apply {name}   (then --yes)")


def _wait_ssh(cfg, ctx, timeout=300):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            with _ssh(cfg, ctx) as ssh:
                ssh.run("true", stream=False)
                return
        except Exception as exc:  # noqa: BLE001 — sshd not up yet on a fresh box
            last = exc
            time.sleep(10)
    raise click.ClickException(f"Could not SSH to {cfg['DROPLET_IP']} with the host key: {last}")


def _check_all(ssh, steps) -> list[tuple]:
    rows = []
    for st in steps:
        code, _, _ = ssh.run(st.check, stream=False)
        rows.append((st, code == 0))
    return rows


@host_group.command("apply")
@click.argument("name")
@click.option("--yes", is_flag=True, help="Apply the drift (default: show it and change nothing).")
@click.option("--tls-ask", default=None, metavar="URL",
              help="Let the edge issue certificates on demand, asking this URL first (a tenant's backend by "
                   "container name). Kept in the host rc as EDGE_TLS_ASK; '' turns it off.")
@_host_rc_opt
@_token_opt
@click.pass_context
def apply(ctx, name, yes, tls_ask, host_rc, token):
    """Reconcile the host to the standard profile. Idempotent: twice = no drift."""
    h = load_host(ctx, name, host_rc, token)
    _require_host(h)
    save_ask = tls_ask is not None and tls_ask.strip() != (h.cfg.get("EDGE_TLS_ASK") or "").strip()
    try:   # before it goes into the rc text: a newline there would be a new rc line
        host_profile.edge_caddyfile(tls_ask=(tls_ask if tls_ask is not None else h.cfg.get("EDGE_TLS_ASK") or "").strip())
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc
    if save_ask:
        h.set("host", {"EDGE_TLS_ASK": tls_ask.strip()})
    cfg = _require_host(h)
    _wait_ssh(cfg, ctx, timeout=60 if not yes else 300)
    with _ssh(cfg, ctx) as ssh:
        steps = host_profile.steps(cfg, install_docker=lambda s: _setup.run(s, cfg))
        rows = _check_all(ssh, steps)
        drift = [st for st, ok in rows if not ok]
        for st, ok in rows:
            mark = click.style("ok   ", fg="green") if ok else click.style("DRIFT", fg="yellow")
            click.echo(f"  {mark} {st.name:<20} {st.want}")
        if not drift:
            if save_ask and yes:
                h.save()
            click.echo(click.style("✓ ", fg="green") + f"{name} matches profile v{host_profile.PROFILE_VERSION}.")
            return
        if not yes:
            click.echo(f"\n{len(drift)} step(s) drifted. Re-run with --yes to apply them.")
            return
        for st in drift:
            click.echo(f"→ {st.name}")
            if callable(st.apply):
                st.apply(ssh)
            else:
                code, out, err = ssh.run(tenancy.locked(st.apply, cfg), stream=False)
                if code != 0:
                    raise click.ClickException(f"{st.name} failed (exit {code}): {(err or out).strip()[-600:]}")
            code, _, _ = ssh.run(st.check, stream=False)
            if code != 0:
                raise click.ClickException(f"{st.name} applied but its check still fails — stopping here.")
    if save_ask:
        h.save()
    click.echo(click.style("✓ ", fg="green") + f"{name} reconciled ({len(drift)} step(s)).")


# ── tenants ──────────────────────────────────────────────────────────────────
@host_group.group("tenant")
def tenant_group():
    """Add or remove a repo on the host."""


def _tenants_update_cmd(slug: str, entry: dict | None) -> str:
    py = ("import json,os,sys;p=sys.argv[1];d=json.load(open(p));t=d.setdefault('tenants',{});"
          "e=json.loads(sys.argv[3]);"
          "t.pop(sys.argv[2],None) if e is None else t.__setitem__(sys.argv[2],e);"
          "n=p+'.ops-new';open(n,'w').write(json.dumps(d,indent=2,sort_keys=True));os.replace(n,p)")
    return f"python3 -c {shlex.quote(py)} {tenancy.HOST_JSON} {shlex.quote(slug)} {shlex.quote(json.dumps(entry))}"


@tenant_group.command("add")
@click.argument("name")
@click.option("--rc", "rc_path", required=True, type=click.Path(exists=True, dir_okay=False, path_type=Path),
              help="The tenant repo's rc.")
@click.option("--target", default="production", show_default=True)
@click.option("--push/--no-push", default=True, show_default=True,
              help="`client push` the tenant rc afterwards (its client then lists the host).")
@_host_rc_opt
@_token_opt
@click.pass_context
def tenant_add(ctx, name, rc_path, target, push, host_rc, token):
    """Give a repo its place on the host: key line, /opt/<slug>, and HOST/IP/key in its rc."""
    h = load_host(ctx, name, host_rc, token)
    cfg = _require_host(h)
    tcfg = load_config(rc_path, target)
    if tenancy.rc_host(tcfg) and tenancy.rc_host(tcfg) != name:
        raise click.ClickException(f"{rc_path} says HOST={tenancy.rc_host(tcfg)}, not {name}. "
                                   f"Remove it from that host first (`operationsdo host tenant rm`).")
    slug = tenancy.slug(tcfg)
    for k in ("EDGE_SITE", "REGISTRY_IMAGE", "COMPOSE_FILE_REGISTRY"):
        if not (tcfg.get(k) or "").strip():
            raise click.ClickException(f"{rc_path} [{target}] has no {k}: a tenant needs it.")
    tag = tenancy.tenant_tag(slug)
    private, public = tenancy.new_keypair(tag)
    entry = {"client": tcfg.get("OPERATIONS_CLIENT_ID") or "", "deploy_path": tcfg["DEPLOY_PATH"],
             "compose_file": tcfg["COMPOSE_FILE_REGISTRY"], "env_file": tcfg.get("ENV_FILE", ".env"),
             "key_fingerprint": fingerprint(public), "added_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
    with _ssh(cfg, ctx) as ssh:
        profile = tenancy.box_profile(ssh)
        if profile is None:
            raise click.ClickException(f"{cfg['DROPLET_IP']} has no {tenancy.HOST_JSON}: run `operationsdo host apply {name} --yes` first.")
        cmd = (f"{tenancy.set_tagged_key_cmd(tag, public)} && install -d -m 750 {shlex.quote(tcfg['DEPLOY_PATH'])} && "
               f"{_tenants_update_cmd(slug, entry)} && echo TENANT_OK")
        _, out, err = ssh.run(tenancy.locked(cmd, cfg), stream=False)
    if "TENANT_OK" not in (out or ""):
        raise click.ClickException(f"tenant add failed on the box: {(err or out).strip()[-600:]}")
    tcfg_key = {"DROPLET_SSH_KEY_B64": _b64(private)}
    with _ssh({**cfg, **tcfg_key}, ctx, pkey=paramiko.Ed25519Key.from_private_key(io.StringIO(private))) as ssh:
        _, out, _ = ssh.run("echo key-auth-ok", stream=False)
    if "key-auth-ok" not in (out or ""):
        raise click.ClickException("The tenant key was installed but does not log in — nothing written to the rc.")
    rc_path.write_text(upsert_rc_text(rc_path.read_text(), target, {
        "HOST": name, "DROPLET_IP": cfg["DROPLET_IP"], "DROPLET_USER": "root", **tcfg_key}, where=str(rc_path)))
    rc_path.chmod(0o600)
    click.echo(click.style("✓ ", fg="green") + f"{slug} is a tenant of {name} ({cfg['DROPLET_IP']}); "
               f"HOST, DROPLET_IP and its own key written to [{target}] in {rc_path}")
    if push and tcfg.get("OPERATIONS_CLIENT_ID"):
        from operations.commands.client_sync import push as _push
        ctx.invoke(_push, slug=tcfg["OPERATIONS_CLIENT_ID"], rc_path=rc_path, target=target,
                   token=tcfg.get("OPERATIONS_API_KEY") or None, yes=True, api_url=None)
    click.echo(f"Next: put the rc in CI (`operationsdo -c {rc_path} gitlab upsert-var`), then deploy.")


@tenant_group.command("rm")
@click.argument("name")
@click.argument("slug")
@click.option("--purge", is_flag=True, help="Also delete /opt/<slug> (volumes are never touched).")
@click.option("--yes", is_flag=True)
@_host_rc_opt
@_token_opt
@click.pass_context
def tenant_rm(ctx, name, slug, purge, yes, host_rc, token):
    """Take a repo off the host: stop its stack, drop its edge site and key line."""
    h = load_host(ctx, name, host_rc, token)
    cfg = _require_host(h)
    with _ssh(cfg, ctx) as ssh:
        profile = tenancy.box_profile(ssh) or {}
        entry = (profile.get("tenants") or {}).get(slug)
        if entry is None:
            raise click.ClickException(f"{slug!r} is not a tenant of {name}. Tenants: "
                                       f"{', '.join(profile.get('tenants') or {}) or 'none'}")
        if not yes:
            click.confirm(f"Stop {slug}'s containers, remove its edge site and SSH key on {name}"
                          f"{' and DELETE ' + entry['deploy_path'] if purge else ''}?", abort=True)
        dp = shlex.quote(entry["deploy_path"])
        site = f"{tenancy.EDGE_SITES_DIR}/{slug}.caddy"
        cmd = (
            f"if [ -d {dp} ]; then cd {dp} && docker compose --env-file {shlex.quote(entry['env_file'])} "
            f"-f {shlex.quote(entry['compose_file'])} down --remove-orphans; cd /; fi; "
            f"rm -f {site} {site}.prev; docker exec {tenancy.EDGE_CONTAINER} caddy reload "
            f"--config {tenancy.EDGE_CADDYFILE} --adapter caddyfile >/dev/null 2>&1; "
            f"{tenancy.set_tagged_key_cmd(tenancy.tenant_tag(slug), None)} && "
            f"{_tenants_update_cmd(slug, None)} && "
            + (f"rm -rf {dp} && " if purge else "") + "echo TENANT_RM_OK"
        )
        _, out, err = ssh.run(tenancy.locked(cmd, cfg), stream=True)
    if "TENANT_RM_OK" not in (out or ""):
        raise click.ClickException(f"tenant rm did not finish: {(err or out or '').strip()[-600:]}")
    click.echo(click.style("✓ ", fg="green") + f"{slug} removed from {name}. Its rc still says HOST={name}: "
               "clear HOST/DROPLET_IP/DROPLET_SSH_KEY_B64 there (or `host tenant add` it elsewhere).")


# ── status / break-glass ─────────────────────────────────────────────────────
@host_group.command("resize")
@click.argument("name")
@click.option("--size", required=True, help="New size slug, e.g. s-2vcpu-4gb.")
@click.option("--disk", is_flag=True,
              help="Also grow the disk. PERMANENT: the box can never be resized down again.")
@click.option("--yes", is_flag=True, help="Skip the confirmation (the box powers off for ~1-2 min).")
@_host_rc_opt
@_token_opt
@click.pass_context
def resize(ctx, name, size, disk, yes, host_rc, token):
    """Resize the host droplet: shutdown → resize → power on → every container back up.

    EVERY tenant is offline while the box is off (~1-2 minutes). Through operations.do only.
    CPU/RAM only by default, which keeps a later resize down possible.
    """
    h = load_host(ctx, name, host_rc, token)
    cfg = _require_host(h)
    machine_id = int(cfg.get("DROPLET_ID") or 0)
    if not machine_id:
        raise click.ClickException(f"host {name}: no DROPLET_ID in its rc")
    api = api_for({}, token=token or (os.environ.get("OPERATIONS_ADMIN_TOKEN") or "").strip() or None)
    machines = api.sdk.machines
    current = (machines.get(machine_id) or {}).get("size") or cfg.get("SIZE") or "?"
    current = current.get("slug") if isinstance(current, dict) else current
    if current == size:
        click.echo(f"host {name} is already {size}.")
        return
    price = next((s.get("monthly_usd") or s.get("price_monthly")
                  for s in machines.sizes(region=cfg.get("REGION") or "fra1") if s.get("slug") == size), None)
    if not yes:
        click.confirm(f"Resize {cfg.get('DROPLET_NAME')} {current} → {size}"
                      f"{f' (${price:.2f}/month)' if price else ''}{' AND GROW THE DISK (permanent)' if disk else ''}? "
                      "Every tenant is offline while the box is off.", abort=True)

    def run(action, **extra):
        started = machines.act(machine_id, action, **extra)
        if started.get("action_id"):
            machines.wait_for_action(machine_id, started["action_id"], timeout=900)
        click.echo(f"  {action} ✓")

    with _ssh(cfg, ctx) as ssh:        # a clean stop first; power_off below is the fallback
        ssh.run("sync; (sleep 2; shutdown -h now) >/dev/null 2>&1 &", stream=False)
    off_by = time.monotonic() + 90
    while time.monotonic() < off_by and (machines.get(machine_id) or {}).get("status") != "off":
        time.sleep(5)
    if (machines.get(machine_id) or {}).get("status") != "off":
        run("power_off")
    run("resize", size=size, **({"disk": True} if disk else {}))
    run("power_on")
    machines.wait_until_active(machine_id, timeout=600)
    _wait_ssh(cfg, ctx)
    with _ssh(cfg, ctx) as ssh:
        # restart policies bring everything back; give them a moment, then report the stragglers
        ssh.run("for i in $(seq 1 30); do docker ps -q >/dev/null 2>&1 && break; sleep 2; done", stream=False)
        _, down, _ = ssh.run("sleep 15; docker ps -a --filter status=exited --filter status=created "
                             "--format '{{.Names}}'", stream=False)
        _, mem, _ = ssh.run("nproc; free -m | awk '/Mem:/{print $2}'", stream=False)
    import re as _re
    h.text = _re.sub(r"(?m)^SIZE=.*$", f"SIZE={size}", h.text)
    h.save()
    cpus, mib = ((mem or "").split() + ["?", "?"])[:2]
    click.echo(click.style("✓ ", fg="green") + f"{name} is {size}: {cpus} vCPU, {mib} MiB")
    if (down or "").strip():
        click.echo(click.style("  not running: " + ", ".join(down.split()), fg="yellow"))


@host_group.command("status")
@click.argument("name")
@_host_rc_opt
@_token_opt
@click.pass_context
def status(ctx, name, host_rc, token):
    """Tenants and their containers, edge sites, keys, disk, and profile drift. Read-only."""
    h = load_host(ctx, name, host_rc, token)
    cfg = _require_host(h)
    with _ssh(cfg, ctx) as ssh:
        profile = tenancy.box_profile(ssh) or {}
        _, ps, _ = ssh.run("docker ps -a --format '{{.Names}}\t{{.Status}}\t"
                           "{{.Label \"com.docker.compose.project.working_dir\"}}'", stream=False)
        _, sites, _ = ssh.run(f"ls {tenancy.EDGE_SITES_DIR} 2>/dev/null", stream=False)
        _, keys, _ = ssh.run(f"awk '{{print $NF}}' {tenancy.AUTHORIZED_KEYS}", stream=False)
        _, disk, _ = ssh.run("df -h / | tail -1; free -m | awk '/Mem:/{print \"mem used \" $3 \"/\" $2 \" MiB\"}'", stream=False)
        rows = _check_all(ssh, host_profile.steps(cfg, install_docker=lambda s: None))
    click.echo(f"host {name} — {cfg.get('DROPLET_NAME')} {cfg['DROPLET_IP']} · profile "
               f"v{profile.get('profile_version', '?')} applied {profile.get('applied_at', 'never')}")
    lines = [ln.split("\t") for ln in (ps or "").strip().splitlines() if ln.strip()]
    for slug in sorted(profile.get("tenants") or {}):
        dp = (profile["tenants"][slug].get("deploy_path") or f"/opt/{slug}").rstrip("/") + "/"
        mine = [ln for ln in lines if len(ln) > 2 and (ln[2] + "/").startswith(dp)]
        site = "site ✓" if f"{slug}.caddy" in (sites or "").split() else "no site"
        click.echo(f"  tenant {slug:<16} {site:<8} " + (", ".join(f"{n} [{s}]" for n, s, _ in mine) or "no containers"))
    edge = next((ln for ln in lines if ln[0] == tenancy.EDGE_CONTAINER), None)
    click.echo(f"  edge   {edge[1] if edge else 'MISSING'}")
    tags = [t for t in (keys or "").split() if t]
    untagged = [t for t in tags if t not in (tenancy.KEY_TAG_HOST, tenancy.KEY_TAG_BREAKGLASS)
                and not t.startswith(tenancy.KEY_TAG_TENANT)]
    click.echo(f"  keys   {', '.join(tags)}" + (click.style(f"  ({len(untagged)} untagged!)", fg="yellow") if untagged else ""))
    for ln in (disk or "").strip().splitlines():
        click.echo(f"  {ln}")
    drift = [st.name for st, ok in rows if not ok]
    click.echo("  drift  " + (click.style(", ".join(drift), fg="yellow") + f" → operationsdo host apply {name} --yes"
                              if drift else click.style("none", fg="green")))


@host_group.command("break-glass")
@click.argument("name")
@click.option("--rotate", is_flag=True, help="Make a new break-glass pair and swap it in.")
@click.option("--out", default=None, help=f"Where the private key goes (default ${BREAKGLASS_DIR_ENV} or {DEFAULT_BREAKGLASS_DIR}).")
@_host_rc_opt
@_token_opt
@click.pass_context
def break_glass(ctx, name, rotate, out, host_rc, token):
    """Show the break-glass fingerprint (rc, box, local file), or --rotate it. Never prints the key."""
    h = load_host(ctx, name, host_rc, token)
    cfg = _require_host(h)
    local = _breakglass_dir(out) / f"{name}-breakglass.pub"
    local_fp = fingerprint(local.read_text().strip()) if local.is_file() else None
    if not rotate:
        click.echo(f"  rc     {cfg.get('BREAKGLASS_FINGERPRINT')}")
        click.echo(f"  local  {local_fp or 'no ' + str(local)}")
        with _ssh(cfg, ctx) as ssh:
            click.echo(f"  box    {(tenancy.box_profile(ssh) or {}).get('breakglass_fingerprint', '?')}")
        return
    private, public = tenancy.new_keypair(tenancy.KEY_TAG_BREAKGLASS)
    with _ssh(cfg, ctx) as ssh:
        cmd = (f"{tenancy.set_tagged_key_cmd(tenancy.KEY_TAG_BREAKGLASS, public)} && "
               f"{host_profile.host_json_apply(name, cfg.get('DROPLET_NAME') or '', fingerprint(public))}")
        _, out_, err = ssh.run(tenancy.locked(cmd, cfg), stream=False)
    if "KEY_OK" not in (out_ or ""):
        raise click.ClickException(f"Could not swap the break-glass line: {(err or out_).strip()}")
    path = _write_breakglass(name, private, public, out)
    with _ssh(cfg, ctx, pkey=paramiko.Ed25519Key.from_private_key(io.StringIO(private))) as ssh:
        _, ok, _ = ssh.run("echo key-auth-ok", stream=False)
    if "key-auth-ok" not in (ok or ""):
        raise click.ClickException(f"The new break-glass key at {path} does not log in. The host key still works; "
                                   "re-run --rotate.")
    h.set("host", {"BREAKGLASS_PUBLIC_KEY": public, "BREAKGLASS_FINGERPRINT": fingerprint(public)})
    h.save(emergency_dir=path.parent)
    click.echo(click.style("✓ ", fg="green") + f"break-glass rotated: {path} ({fingerprint(public)}). "
               "Copy it to your vault.")
