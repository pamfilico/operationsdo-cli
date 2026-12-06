"""The standard profile of a shared host, as steps that each CHECK and, on drift, APPLY.

``operationsdo host apply`` runs every check and shows the drift; ``--yes`` applies only the
drifted steps, in order. Every apply is idempotent and re-checked afterwards, so running it twice
is a no-op the second time. The profile is the same for every host on purpose: hardening a box
several repos share is the host's job, never a tenant's (operations/tenancy.py).

Order matters: authorized_keys before sshd (password login goes off only once the host and
break-glass keys are in place), docker before the edge.
"""

from __future__ import annotations

import json
import re
import shlex
from dataclasses import dataclass
from typing import Callable

from operations import tenancy

#: Bump when a step's desired state changes; host.json records what was last applied.
PROFILE_VERSION = 1

EDGE_IMAGE_DEFAULT = "caddy:2.11.4-alpine"
EDGE_DIR = "/srv/edge"
FIREWALL = ("22/tcp", "80/tcp", "443/tcp", "443/udp")

DAEMON_JSON = {
    "live-restore": True,
    "log-driver": "json-file",
    "log-opts": {"max-size": "10m", "max-file": "3"},
}

SSHD_DROPIN = "/etc/ssh/sshd_config.d/00-ops-host.conf"
#: sshd keeps the FIRST value it reads, and 00- sorts before cloud-init's 50- drop-in.
SSHD_SETTINGS = (
    "PasswordAuthentication no\n"
    "KbdInteractiveAuthentication no\n"
    "PermitRootLogin prohibit-password\n"
    "MaxAuthTries 3\n"
    "X11Forwarding no\n"
)

FAIL2BAN_JAIL = "[sshd]\nenabled = true\nmaxretry = 5\nfindtime = 10m\nbantime = 1h\n"

UNATTENDED = (
    'APT::Periodic::Update-Package-Lists "1";\n'
    'APT::Periodic::Unattended-Upgrade "1";\n'
    # A reboot restarts every tenant at once: the host owner schedules it.
    'Unattended-Upgrade::Automatic-Reboot "false";\n'
)


@dataclass
class Step:
    name: str
    #: Remote shell; exit 0 means "in the desired state".
    check: str
    #: Remote shell, or a Python callable(ssh) for steps that reuse existing commands.
    apply: str | Callable
    #: Shown in the diff.
    want: str


def _write_file(path: str, content: str, mode: str = "644") -> str:
    return (f"install -d -m 755 {shlex.quote(path.rsplit('/', 1)[0])} && "
            f"printf '%s' {shlex.quote(content)} > {shlex.quote(path)}.ops-new && "
            f"chmod {mode} {shlex.quote(path)}.ops-new && mv {shlex.quote(path)}.ops-new {shlex.quote(path)}")


def _same_file(path: str, content: str) -> str:
    return f"printf '%s' {shlex.quote(content)} | cmp -s - {shlex.quote(path)}"


def edge_caddyfile(acme_email: str = "", tls_ask: str = "") -> str:
    """The host's Caddyfile. Global options are the host's alone: a tenant's site file cannot set them.

    ``tls_ask`` (host rc ``EDGE_TLS_ASK``) lets one tenant serve hostnames it learns at runtime
    (``tls { on_demand }`` in its site file): Caddy asks that URL before every such certificate and
    issues only on a 2xx. Sites with explicit names never use it.
    """
    opts = []
    if acme_email:
        opts.append(f"\temail {acme_email}\n")
    if tls_ask:
        if not re.fullmatch(r"https?://[A-Za-z0-9._-]+(:[0-9]+)?(/[A-Za-z0-9._~/-]*)?", tls_ask):
            raise ValueError("EDGE_TLS_ASK must be a plain http(s) URL, e.g. http://shop_backend:5000/domains/check")
        opts.append(f"\ton_demand_tls {{\n\t\task {tls_ask}\n\t}}\n")
    head = "{\n" + "".join(opts) + "}\n\n" if opts else ""
    return (f"{head}# Each tenant's sites: /srv/edge/sites/<slug>.caddy, installed by its deploy.\n"
            "import /etc/caddy/sites/*.caddy\n")


def _edge_reconfigure(caddyfile: str) -> str:
    """Change the RUNNING edge's Caddyfile: in place, validated, restored on failure, no restart.

    The file is a single-file bind mount, which follows the inode: replacing it with ``mv`` leaves the
    container on the old content, and the reload then succeeds without changing anything.
    """
    f = f"{EDGE_DIR}/Caddyfile"
    caddy = f"docker exec {tenancy.EDGE_CONTAINER} caddy"
    cfg = f"--config {tenancy.EDGE_CADDYFILE} --adapter caddyfile"
    return (f"cp {f} {f}.prev && printf '%s' {shlex.quote(caddyfile)} > {f} && "
            f"if docker exec {tenancy.EDGE_CONTAINER} cat {tenancy.EDGE_CADDYFILE} | cmp -s - {f} && "
            f"{caddy} validate {cfg} >/dev/null && {caddy} reload {cfg}; then rm -f {f}.prev; "
            f"else cat {f}.prev > {f}; {caddy} reload {cfg} >/dev/null 2>&1; "
            "echo 'the edge refused the new Caddyfile; the previous one is back' >&2; exit 1; fi")


def authorized_keys_want(host_pub: str, breakglass_pub: str) -> tuple[str, str]:
    """(shell producing the desired file on the box, its check). Tenant lines are kept as they are."""
    host = f"{_blob(host_pub)} {tenancy.KEY_TAG_HOST}"
    bg = f"{_blob(breakglass_pub)} {tenancy.KEY_TAG_BREAKGLASS}"
    f = tenancy.AUTHORIZED_KEYS
    want = (f"{{ awk '$NF ~ /^{tenancy.KEY_TAG_TENANT}/' {f} 2>/dev/null; "
            f"printf '%s\\n' {shlex.quote(host)} {shlex.quote(bg)}; }}")
    check = f"[ -f {f} ] && [ \"$({want} | sort)\" = \"$(sort {f})\" ]"
    apply = (f"install -d -m 700 /root/.ssh && touch {f} && {want} > {f}.ops-new && "
             f"chmod 600 {f}.ops-new && mv {f}.ops-new {f}")
    return apply, check


def _blob(public_line: str) -> str:
    """``ssh-ed25519 AAAA…`` without its comment: the comment is replaced by our tag."""
    parts = public_line.split()
    if len(parts) < 2:
        raise ValueError("not an OpenSSH public key line")
    return f"{parts[0]} {parts[1]}"


def host_json_apply(host: str, droplet: str, breakglass_fp: str) -> str:
    """Merge host.json: identity + profile version; the tenants list is kept as it is."""
    patch = json.dumps({"host": host, "droplet": droplet, "profile_version": PROFILE_VERSION,
                        "breakglass_fingerprint": breakglass_fp})
    py = ("import json,os,sys,datetime;p=sys.argv[1];d={};"
          "d=json.load(open(p)) if os.path.exists(p) else {};"
          "d.update(json.loads(sys.argv[2]));d.setdefault('tenants',{});"
          "d['applied_at']=datetime.datetime.now(datetime.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ');"
          "t=p+'.ops-new';open(t,'w').write(json.dumps(d,indent=2,sort_keys=True));os.chmod(t,0o644);os.replace(t,p)")
    return (f"install -d -m 755 /etc/ops && python3 -c {shlex.quote(py)} "
            f"{tenancy.HOST_JSON} {shlex.quote(patch)}")


def host_json_check(host: str) -> str:
    py = ("import json,sys;d=json.load(open(sys.argv[1]));"
          f"sys.exit(0 if d.get('host')==sys.argv[2] and d.get('profile_version')=={PROFILE_VERSION} else 1)")
    return f"python3 -c {shlex.quote(py)} {tenancy.HOST_JSON} {shlex.quote(host)} 2>/dev/null"


def steps(cfg: dict, *, install_docker: Callable) -> list[Step]:
    """The profile for this host. ``cfg`` is the host rc's [host] section merged with [production]."""
    host = cfg["HOST_NAME"]
    swap = cfg.get("SWAP") or "2G"
    image = cfg.get("EDGE_IMAGE") or EDGE_IMAGE_DEFAULT
    caddyfile = edge_caddyfile(cfg.get("ACME_EMAIL") or "", (cfg.get("EDGE_TLS_ASK") or "").strip())
    daemon = json.dumps(DAEMON_JSON, indent=2, sort_keys=True) + "\n"
    ak_apply, ak_check = authorized_keys_want(cfg["HOST_PUBLIC_KEY"], cfg["BREAKGLASS_PUBLIC_KEY"])
    fw_want = " ".join(sorted(f"allow {r}" for r in FIREWALL))
    fw_now = "$(ufw show added 2>/dev/null | sed -n 's/^ufw //p' | LC_ALL=C sort | tr '\\n' ' ' | sed 's/ $//')"
    edge_run = (
        f"docker run -d --name {tenancy.EDGE_CONTAINER} --restart unless-stopped --network edge "
        "-p 80:80 -p 443:443 -p 443:443/udp "
        "--cap-drop ALL --cap-add NET_BIND_SERVICE --security-opt no-new-privileges:true "
        "--read-only --tmpfs /tmp --memory 256m "
        f"-v {EDGE_DIR}/Caddyfile:{tenancy.EDGE_CADDYFILE}:ro "
        f"-v {tenancy.EDGE_SITES_DIR}:/etc/caddy/sites:ro "
        f"-v edge_data:/data -v edge_config:/config {shlex.quote(image)}"
    )
    return [
        Step("docker", "command -v docker >/dev/null && docker compose version >/dev/null 2>&1",
             install_docker, "docker engine + compose plugin"),
        Step("swap", "swapon --show=NAME --noheadings | grep -qx /swapfile",
             (f"[ -f /swapfile ] || {{ fallocate -l {shlex.quote(swap)} /swapfile && chmod 600 /swapfile "
              "&& mkswap /swapfile >/dev/null; }; swapon /swapfile 2>/dev/null; "
              "grep -q '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab"),
             f"/swapfile ({swap})"),
        Step("docker-daemon", _same_file("/etc/docker/daemon.json", daemon),
             (_write_file("/etc/docker/daemon.json", daemon) + " && "
              # live-restore keeps containers up across a daemon restart once it is ACTIVE; until
              # then a restart stops them, so with tenants running only reload (log opts then apply
              # to containers created from now on).
              "if [ -z \"$(docker ps -q)\" ]; then systemctl restart docker; else systemctl reload docker; fi"),
             "live-restore, json-file logs 10m x 3"),
        Step("unattended-upgrades",
             "dpkg -s unattended-upgrades >/dev/null 2>&1 && " + _same_file("/etc/apt/apt.conf.d/52ops-host", UNATTENDED),
             ("DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -q unattended-upgrades >/dev/null && "
              + _write_file("/etc/apt/apt.conf.d/52ops-host", UNATTENDED)),
             "security updates daily, never an automatic reboot"),
        Step("authorized_keys", ak_check, ak_apply,
             "ops-host + ops-breakglass + each ops-tenant:<slug> line; nothing else"),
        Step("sshd", _same_file(SSHD_DROPIN, SSHD_SETTINGS) + " && sshd -T 2>/dev/null | grep -qx 'passwordauthentication no'",
             (f"grep -q ' {tenancy.KEY_TAG_HOST}$' {tenancy.AUTHORIZED_KEYS} || {{ echo 'no ops-host key: refusing to turn passwords off'; exit 1; }}; "
              + _write_file(SSHD_DROPIN, SSHD_SETTINGS) + " && sshd -t && systemctl reload ssh"),
             "keys only, root by key only, 3 tries"),
        Step("fail2ban",
             "systemctl is-active --quiet fail2ban && " + _same_file("/etc/fail2ban/jail.d/ops-host.conf", FAIL2BAN_JAIL),
             ("DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -q fail2ban >/dev/null && "
              + _write_file("/etc/fail2ban/jail.d/ops-host.conf", FAIL2BAN_JAIL)
              + " && systemctl enable --now fail2ban >/dev/null 2>&1 && systemctl restart fail2ban"),
             "sshd jail: 5 tries / 10m → 1h ban"),
        Step("firewall",
             f"ufw status 2>/dev/null | grep -q 'Status: active' && [ \"{fw_now}\" = {shlex.quote(fw_want)} ]",
             ("DEBIAN_FRONTEND=noninteractive apt-get -o DPkg::Lock::Timeout=600 install -y -q ufw >/dev/null; "
              "ufw default deny incoming >/dev/null; ufw default allow outgoing >/dev/null; "
              + "; ".join(f"ufw allow {r} >/dev/null" for r in FIREWALL) + "; "
              # Remove what is not declared — reconcile, never only append.
              f"want={shlex.quote('|' + '|'.join(f'allow {r}' for r in FIREWALL) + '|')}; "
              "ufw show added | sed -n 's/^ufw //p' | while IFS= read -r r; do "
              "case \"$want\" in *\"|$r|\"*) ;; *) ufw --force delete $r >/dev/null;; esac; done; "
              "ufw --force enable >/dev/null"),
             "deny in; allow " + ", ".join(FIREWALL)),
        Step("edge",
             (f"docker network inspect edge >/dev/null 2>&1 && "
              + _same_file(f"{EDGE_DIR}/Caddyfile", caddyfile) + " && "
              f"[ \"$(docker inspect -f '{{{{.Config.Image}}}} {{{{.State.Running}}}}' {tenancy.EDGE_CONTAINER} 2>/dev/null)\" = {shlex.quote(image + ' true')} ]"),
             (f"install -d -m 755 {tenancy.EDGE_SITES_DIR} && "
              "{ docker network inspect edge >/dev/null 2>&1 || docker network create edge >/dev/null; } && "
              f"if [ \"$(docker inspect -f '{{{{.Config.Image}}}} {{{{.State.Running}}}}' {tenancy.EDGE_CONTAINER} 2>/dev/null)\" = {shlex.quote(image + ' true')} ]; "
              f"then {_edge_reconfigure(caddyfile)}; "
              f"else {_write_file(f'{EDGE_DIR}/Caddyfile', caddyfile)}; docker rm -f {tenancy.EDGE_CONTAINER} >/dev/null 2>&1; {edge_run} >/dev/null; fi"),
             f"Caddy {image} on :80/:443, network 'edge', sites from {tenancy.EDGE_SITES_DIR}"),
        Step("host.json", host_json_check(host),
             host_json_apply(host, cfg.get("DROPLET_NAME") or "", cfg.get("BREAKGLASS_FINGERPRINT") or ""),
             f"{tenancy.HOST_JSON}: host={host}, profile v{PROFILE_VERSION}, tenants kept"),
    ]
