"""`operationsdo droplet harden` — apply a declarative security baseline to the droplet over SSH.

The baseline is declared per-droplet in a ``[security]`` section of the .operationsdorc, with one
``[[module]]`` sub-table per hardening module. Modules are independent and idempotent:

    [security]

    [[fail2ban]]
    enabled  = true
    maxretry = 4
    findtime = 10m
    bantime  = 1h
    ignoreip = 198.51.100.7

    [[ufw]]
    enabled   = true
    allow_tcp = 22,80,443

    [[secrets]]
    enabled = true
    mode    = 600            # chmod <DEPLOY_PATH>/.env*

    [[ssh]]                  # OPT-IN + guarded (see harden_ssh)
    enabled          = false
    permit_root      = prohibit-password
    disable_password = false
    maxauthtries     = 3

Usage:
    operationsdo -c <rc> -t <target> harden                # run every enabled module
    operationsdo -c <rc> -t <target> harden fail2ban ufw   # run only the named modules
    operationsdo -c <rc> -t <target> harden --check        # read-only: report current state, change nothing
    operationsdo --dry-run ... harden                       # print the commands without executing

To add a new module: add a ``[[name]]`` block to the rc and a handler entry in HANDLERS below.
"""

from __future__ import annotations

import re
from pathlib import Path

import click

from operations import tenancy

from operations.config import find_config, validate
from operations.ssh import SSHConnection, load_private_key

SSH_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD"]


# ── [security] parser (INI-with-[[sub-tables]]; independent of the main configparser load) ──
def parse_security(path: Path) -> dict[str, dict[str, str]]:
    """Return {module_name: {key: value}} for the [[..]] sub-tables under [security]."""
    modules: dict[str, dict[str, str]] = {}
    in_security = False
    current: str | None = None
    for raw in Path(path).read_text().splitlines():
        line = raw.strip()
        if not line or line[0] in "#;":
            continue
        sub = re.match(r"^\[\[([^\]]+)\]\]$", line)          # [[module]]
        if sub:
            if in_security:
                current = sub.group(1).strip().lower()
                modules.setdefault(current, {})
            continue
        sec = re.match(r"^\[([^\]]+)\]$", line)               # [section]
        if sec:
            in_security = sec.group(1).strip().lower() == "security"
            current = None
            continue
        if in_security and current is not None and ("=" in line or ":" in line):
            sep = "=" if "=" in line else ":"
            key, val = line.split(sep, 1)
            modules[current][key.strip().lower()] = val.strip().strip('"').strip("'")
    return modules


def _truthy(v: str | None, default: bool = True) -> bool:
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on", "enabled")


def _run(ssh: SSHConnection, cmd: str, check_mode: bool) -> None:
    # In --check we only ever call this with read-only probes; stream=False keeps output tidy.
    code, out, err = ssh.run(cmd, stream=False)
    if out.strip():
        click.echo("\n".join("    " + ln for ln in out.strip().splitlines()))
    if code != 0 and err.strip():
        click.echo(click.style(f"    ! exit {code}: {err.strip()[:200]}", fg="yellow"))


# ── Module handlers ────────────────────────────────────────────────────────────────────────
def harden_fail2ban(ssh, config, mod, *, check, dry_run):
    click.echo(click.style("• fail2ban", bold=True))
    if check:
        _run(ssh, "systemctl is-active fail2ban 2>/dev/null || echo inactive; "
                  "fail2ban-client status sshd 2>/dev/null | grep -E 'Currently banned|Total banned' "
                  "|| echo '(sshd jail not configured)'", True)
        return
    maxretry = mod.get("maxretry", "4")
    findtime = mod.get("findtime", "10m")
    bantime = mod.get("bantime", "1h")
    ignoreip = ("127.0.0.1/8 ::1 " + mod.get("ignoreip", "")).strip()
    script = (
        "export DEBIAN_FRONTEND=noninteractive; "
        "apt-get update -qq && apt-get install -y -qq fail2ban >/dev/null; "
        "install -d /etc/fail2ban/jail.d; "
        "printf '%s\\n' "
        "'[sshd]' 'enabled = true' 'backend = systemd' "
        f"'maxretry = {maxretry}' 'findtime = {findtime}' 'bantime = {bantime}' "
        f"'ignoreip = {ignoreip}' > /etc/fail2ban/jail.d/sshd.local; "
        "systemctl enable --now fail2ban >/dev/null 2>&1; systemctl restart fail2ban; "
        "echo 'fail2ban configured'"
    )
    ssh.run(script, stream=True)


def harden_ufw(ssh, config, mod, *, check, dry_run):
    click.echo(click.style("• ufw", bold=True))
    if check:
        _run(ssh, "ufw status verbose 2>/dev/null | head -12 || echo 'ufw not installed'", True)
        return
    allow_tcp = [p.strip() for p in mod.get("allow_tcp", "22,80,443").split(",") if p.strip()]
    allows = "; ".join(f"ufw allow {p}/tcp" for p in allow_tcp)
    script = (
        "export DEBIAN_FRONTEND=noninteractive; "
        "command -v ufw >/dev/null || apt-get install -y -qq ufw >/dev/null; "
        f"{allows}; "
        "ufw default deny incoming; ufw default allow outgoing; "
        "ufw --force enable; echo 'ufw enabled'"
    )
    ssh.run(script, stream=True)


def _secret_targets(config, mod):
    """The real deployed secret file(s): default to the ENV_FILE (e.g. .env.do / .env.ocean), not
    every .env* (committed .env.example/.envrc get reset to 644 by the deploy's git sync and aren't
    secrets). Override with `files = a, b` in the [[secrets]] block for extra secret files."""
    deploy_path = config.get("DEPLOY_PATH", "/opt")
    files = mod.get("files") or config.get("ENV_FILE", ".env")
    return " ".join(f"{deploy_path}/{f.strip()}" for f in files.replace(",", " ").split() if f.strip())


def harden_secrets(ssh, config, mod, *, check, dry_run):
    click.echo(click.style("• secrets (env file perms)", bold=True))
    mode = mod.get("mode", "600")
    targets = _secret_targets(config, mod)
    if check:
        _run(ssh, f"stat -c '%a %U %n' {targets} 2>/dev/null || echo '(none)'", True)
        return
    ssh.run(f"chmod {mode} {targets} 2>/dev/null; stat -c '%a %n' {targets}; echo 'secret perms set'",
            stream=True)


def harden_ssh(ssh, config, mod, *, check, dry_run):
    click.echo(click.style("• ssh (login hardening)", bold=True))
    if check:
        _run(ssh, "sshd -T 2>/dev/null | grep -E "
                  "'^(permitrootlogin|passwordauthentication|maxauthtries|x11forwarding)\\b'", True)
        return
    permit_root = mod.get("permit_root", "prohibit-password")
    disable_password = _truthy(mod.get("disable_password"), default=False)
    maxauthtries = mod.get("maxauthtries", "3")
    pw_val = "no" if disable_password else "yes"
    # GUARD: never disable password auth unless a root key is present, or we'd lock out the deploy.
    if disable_password:
        guard = ('if [ ! -s /root/.ssh/authorized_keys ]; then '
                 'echo "REFUSING: disable_password=true but /root/.ssh/authorized_keys is empty — '
                 'would lock out"; exit 3; fi')
    else:
        guard = "true"
    script = (
        f"{guard}; "
        # Normalize the ordering-sensitive keys in the main config AND every drop-in, so nothing
        # earlier/later overrides us; then verify the effective values with `sshd -T`.
        f"sed -ri 's/^[#[:space:]]*PermitRootLogin.*/PermitRootLogin {permit_root}/' /etc/ssh/sshd_config; "
        f"sed -ri 's/^[#[:space:]]*PasswordAuthentication.*/PasswordAuthentication {pw_val}/' /etc/ssh/sshd_config; "
        "for f in /etc/ssh/sshd_config.d/*.conf; do [ -e \"$f\" ] && sed -ri "
        f"-e 's/^[#[:space:]]*PermitRootLogin.*/PermitRootLogin {permit_root}/' "
        f"-e 's/^[#[:space:]]*PasswordAuthentication.*/PasswordAuthentication {pw_val}/' \"$f\"; done; "
        "printf '%s\\n' 'KbdInteractiveAuthentication no' 'X11Forwarding no' "
        f"'MaxAuthTries {maxauthtries}' > /etc/ssh/sshd_config.d/99-ops-hardening.conf; "
        "sshd -t && systemctl reload ssh && printf 'effective: ' && "
        "sshd -T | grep -iE '^(permitrootlogin|passwordauthentication|maxauthtries)'"
    )
    ssh.run(script, stream=True)


def harden_swap(ssh, config, mod, *, check, dry_run):
    click.echo(click.style("• swap", bold=True))
    if check:
        _run(ssh, "swapon --show 2>/dev/null || echo '(no swap)'; free -h | awk '/Swap/'", True)
        return
    size = mod.get("size", "2G")
    swappiness = mod.get("swappiness", "10")
    script = (
        "if swapon --show | grep -q '/swapfile'; then echo 'swap already active'; else "
        f"fallocate -l {size} /swapfile 2>/dev/null || dd if=/dev/zero of=/swapfile bs=1M count=2048; "
        "chmod 600 /swapfile; mkswap /swapfile; swapon /swapfile; "
        "grep -qE '^/swapfile ' /etc/fstab || echo '/swapfile none swap sw 0 0' >> /etc/fstab; fi; "
        f"sysctl -w vm.swappiness={swappiness} >/dev/null; "
        f"grep -qE '^vm.swappiness' /etc/sysctl.conf || echo 'vm.swappiness={swappiness}' >> /etc/sysctl.conf; "
        "swapon --show"
    )
    ssh.run(script, stream=True)


def harden_docker(ssh, config, mod, *, check, dry_run):
    click.echo(click.style("• docker daemon", bold=True))
    if check:
        _run(ssh, "docker info 2>/dev/null | grep -iE 'Live Restore|userland' || echo '(docker info unavailable)'", True)
        return
    live_restore = _truthy(mod.get("live_restore"), default=True)
    # userland_proxy: only touch it if explicitly set (changing it needs a daemon restart).
    up_raw = mod.get("userland_proxy")
    # Merge into /etc/docker/daemon.json with python3 (present on Ubuntu), validate, then reload
    # (applies live-restore) and, only if userland_proxy is set, restart (live-restore keeps
    # containers running across the restart).
    settings = f'{{"live-restore": {str(live_restore).lower()}'
    if up_raw is not None:
        settings += f', "userland-proxy": {str(_truthy(up_raw)).lower()}'
    settings += "}"
    need_restart = "1" if up_raw is not None else "0"
    script = (
        "python3 - <<'PYEOF'\n"
        "import json, os\n"
        "p='/etc/docker/daemon.json'\n"
        "d={}\n"
        "if os.path.exists(p):\n"
        "    try: d=json.load(open(p))\n"
        "    except Exception: d={}\n"
        f"d.update(json.loads('{settings}'))\n"
        "open(p,'w').write(json.dumps(d, indent=2))\n"
        "print('daemon.json ->', json.dumps(d))\n"
        "PYEOF\n"
        "python3 -c \"import json;json.load(open('/etc/docker/daemon.json'))\" || { echo 'INVALID daemon.json — aborting'; exit 1; }\n"
        "systemctl reload docker && echo 'docker reloaded (live-restore applied)'\n"
        f"if [ {need_restart} = 1 ]; then systemctl restart docker && echo 'docker restarted (userland-proxy applied; live-restore kept containers up)'; fi\n"
        "docker info 2>/dev/null | grep -iE 'Live Restore|userland'"
    )
    ssh.run(script, stream=True)


def harden_updates(ssh, config, mod, *, check, dry_run):
    click.echo(click.style("• system updates", bold=True))
    if check:
        _run(ssh, "echo pending=$(apt-get -s upgrade 2>/dev/null | grep -c '^Inst'); "
                  "echo reboot_required=$([ -f /var/run/reboot-required ] && echo yes || echo no)", True)
        return
    reboot = _truthy(mod.get("reboot"), default=False)
    # Non-interactive, keep existing config files on conflict (no dpkg prompts).
    script = (
        "export DEBIAN_FRONTEND=noninteractive; apt-get update -qq; "
        "apt-get -y -qq -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold upgrade; "
        "apt-get -y -qq autoremove; "
        "echo \"pending after upgrade: $(apt-get -s upgrade 2>/dev/null | grep -c '^Inst')\""
    )
    if reboot:
        # schedule +1 min so this SSH command returns cleanly before the box goes down
        script += (
            "; if [ -f /var/run/reboot-required ]; then "
            "echo 'reboot required -> scheduling reboot in 1 min'; "
            "shutdown -r +1 'operationsdo droplet harden: applying kernel/security updates'; "
            "else echo 'no reboot required'; fi"
        )
    ssh.run(script, stream=True)


# Order used when running "all"; ssh + updates last (most disruptive). Add new modules here.
HANDLERS = {
    "fail2ban": harden_fail2ban,
    "ufw": harden_ufw,
    "secrets": harden_secrets,
    "swap": harden_swap,
    "docker": harden_docker,
    "ssh": harden_ssh,
    "updates": harden_updates,
}


def run(ctx, modules: list[str], check: bool) -> None:
    """Per-rc hardening. Refused on a shared host (the host's profile: `operationsdo host apply`)."""
    config = ctx.obj.get("config")
    if config is None:
        raise click.UsageError(f"Config file not found: {ctx.obj.get('_config_path', '.operationsdorc')}")
    validate(config, SSH_KEYS)
    if not check:
        tenancy.refuse_host_owned("harden", config)

    path = find_config(ctx.obj.get("config_path"), ctx.obj.get("target", "production"))
    security = parse_security(path)
    if not security:
        raise click.UsageError(
            f"No [security] section with [[modules]] found in {path}. "
            "Add one (see suite.operationsdorc.example)."
        )

    unknown = [m for m in modules if m not in HANDLERS]
    if unknown:
        raise click.UsageError(
            f"Unknown module(s): {', '.join(unknown)}. Known: {', '.join(HANDLERS)}"
        )

    if modules:
        selected = list(modules)                       # explicit: run even if enabled=false
    else:
        selected = [m for m in HANDLERS if m in security and _truthy(security[m].get("enabled"))]
    if not selected:
        click.echo("No security modules enabled in [security]. Nothing to do.")
        return

    verb = "Checking" if check else ("Would apply (dry-run)" if ctx.obj["dry_run"] else "Applying")
    click.echo(f"{verb} security modules: {', '.join(selected)}\n")

    # --check always reads live (never dry); apply/report respects the global --dry-run.
    conn_dry = False if check else ctx.obj["dry_run"]
    with SSHConnection(
        host=config["DROPLET_IP"], user=config["DROPLET_USER"],
        password=config.get("DROPLET_PASSWORD", ""), pkey=load_private_key(config),
        dry_run=conn_dry, verbose=ctx.obj["verbose"],
    ) as ssh:
        if not check:
            tenancy.refuse_host_owned("harden", config, ssh)
        for name in selected:
            HANDLERS[name](ssh, config, security.get(name, {}), check=check, dry_run=ctx.obj["dry_run"])
            click.echo("")
