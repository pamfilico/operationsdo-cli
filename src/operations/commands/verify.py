"""`operationsdo droplet verify` — reusable post-deploy health check.

Runnable from ANY deployment project: it reads that project's .operationsdorc and asserts the
deployment is actually healthy. Self-contained (does not touch preflight). Checks:

    ssh         — SSH reachable with the configured auth (key preferred, password fallback)
    containers  — every running container is Up and none are unhealthy/restarting
    nonroot     — first-party containers run as non-root (NONROOT_EXCEPTIONS allow-lists names)
    http        — each URL in HEALTHCHECK_URLS (comma-separated in the rc) responds < 400
    security    — if the rc has a [security] section, its enabled modules are actually active
                  (fail2ban/ufw active, env-file perms) — reuses the `operationsdo droplet harden` config
    malware     — no container runs deleted/tmp/random-named/impersonating processes or talks
                  to miner/C2 ports, and the HOST has no tmp/deleted-binary processes, stray crons,
                  new units, C2 connections or password SSH (reuses `operationsdo droplet scan procs conns host`)
    nextjs      — no container ships a Next.js/React below the RSC-RCE safe floor (`operationsdo droplet scan nextjs`)
    smtp        — self-hosted SMTP receiver liveness (banner/EHLO/STARTTLS/cert/MX) when the rc has
                  SMTP_BANNER_HOSTNAME (see verify_smtp.py); skipped otherwise

    operationsdo -c <rc> -t <target> verify                 # run all
    operationsdo -c <rc> -t <target> verify ssh containers  # run only these
    operationsdo --dry-run ... verify                        # list what would run (skips network/SSH)

Exits non-zero if any check fails — so it works in CI / cron as a smoke test.
"""

from __future__ import annotations

import re
import socket
from contextlib import contextmanager
from pathlib import Path
from urllib.parse import urlparse

import click
import requests

from operations.config import find_config, validate
from operations.ssh import SSHConnection, load_private_key
from operations.commands import scan as _scan

SYM_PASS = "✓"
SYM_FAIL = "✗"
SYM_SKIP = "⊘"


class Result:
    def __init__(self, name, passed, message="", skipped=False):
        self.name = name
        self.passed = passed
        self.message = message
        self.skipped = skipped


def _ok(name, message=""):
    return Result(name, True, message)


def _fail(name, message=""):
    return Result(name, False, message)


def _skip(name, message=""):
    return Result(name, True, message, skipped=True)


# ── checks: each takes (config, conn, config_path); conn is None in dry-run ──────────────────
def check_ssh(config, conn, config_path):
    if conn is None:
        return _skip("SSH reachable", "dry-run")
    rc, out, _ = conn.run("echo ok", stream=False)
    host = config.get("DROPLET_IP", "")
    if rc == 0 and "ok" in out:
        return _ok(f"SSH reachable ({host})")
    return _fail("SSH reachable", "no response")


def check_containers(config, conn, config_path):
    if conn is None:
        return _skip("Containers healthy", "dry-run")
    rc, out, _ = conn.run("docker ps --format '{{.Names}}|{{.Status}}'", stream=False)
    if rc != 0:
        return _fail("Containers healthy", "docker ps failed")
    rows = [ln for ln in out.strip().splitlines() if "|" in ln]
    if not rows:
        return _fail("Containers healthy", "no running containers")
    bad = []
    for ln in rows:
        name, status = ln.split("|", 1)
        s = status.lower()
        if "unhealthy" in s or "restarting" in s or not s.startswith("up"):
            bad.append(name.strip())
    if bad:
        return _fail("Containers healthy", f"{len(bad)} not healthy: {', '.join(bad[:6])}")
    return _ok(f"Containers healthy ({len(rows)} up)")


def check_nonroot(config, conn, config_path):
    """First-party containers (images from our registry) run as non-root.

    Third-party base images (caddy/redis/minio/…) are skipped. Names matching NONROOT_EXCEPTIONS
    (comma-separated substrings in the rc) are allowed to run as root (e.g. the Playwright scraper).
    """
    if conn is None:
        return _skip("Containers non-root", "dry-run")
    exceptions = [e.strip() for e in config.get("NONROOT_EXCEPTIONS", "").split(",") if e.strip()]
    cmd = (
        "for c in $(docker ps --format '{{.Names}}'); do "
        "printf '%s|%s|%s\\n' \"$c\" "
        "\"$(docker inspect -f '{{.Config.User}}' \"$c\")\" "
        "\"$(docker inspect -f '{{.Config.Image}}' \"$c\")\"; done"
    )
    rc, out, _ = conn.run(cmd, stream=False)
    if rc != 0:
        return _fail("Containers non-root", "docker inspect failed")
    root_ours, checked = [], 0
    for ln in out.strip().splitlines():
        parts = ln.split("|")
        if len(parts) != 3:
            continue
        name, user, image = (p.strip() for p in parts)
        if "registry.gitlab.com" not in image:  # third-party image — not ours to harden
            continue
        if any(ex in name for ex in exceptions):
            continue
        checked += 1
        if user in ("", "root", "0"):
            root_ours.append(name)
    if not checked:
        return _skip("Containers non-root", "no first-party containers matched")
    if root_ours:
        return _fail("Containers non-root", f"{len(root_ours)} running as root: {', '.join(root_ours[:6])}")
    return _ok(f"Containers non-root ({checked} checked)")


def _is_dns_failure(exc):
    """True when a requests failure was the hostname not resolving, not the server refusing."""
    seen, cur = set(), exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, socket.gaierror):
            return True
        # urllib3 wraps gaierror in NameResolutionError; match on the type name so this holds
        # across urllib3 versions.
        if "NameResolutionError" in type(cur).__name__ or "Name or service not known" in str(cur):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


@contextmanager
def _dns_pinned(host, ip):
    """Resolve `host` to `ip` for the duration of the block, leaving SNI and certificate
    validation intact — the stdlib equivalent of `curl --resolve`."""
    real = socket.getaddrinfo

    def fake(h, port, *args, **kwargs):
        return real(ip, port, *args, **kwargs) if h == host else real(h, port, *args, **kwargs)

    socket.getaddrinfo = fake
    try:
        yield
    finally:
        socket.getaddrinfo = real


def _describe_http_failure(url, exc, droplet_ip):
    """Turn an exception into something an operator can act on.

    A bare `[ConnectionError]` cannot tell an expired domain from a dead app from a stale
    local resolver — and those need opposite responses. When the name does not resolve we
    re-run the same request pinned at the droplet to establish whether the app is actually up.
    """
    if not _is_dns_failure(exc):
        return f"{url} [{type(exc).__name__}]"

    host = urlparse(url).hostname or ""
    if not droplet_ip:
        return f"{url} [DNS: {host} does not resolve]"

    try:
        with _dns_pinned(host, droplet_ip):
            resp = requests.get(url, timeout=15, allow_redirects=False)
    except Exception:  # noqa: BLE001 — the pinned probe is best-effort extra signal
        return f"{url} [DNS: {host} does not resolve, and the droplet does not serve it either]"

    if resp.status_code >= 400:
        return f"{url} [DNS: {host} does not resolve; droplet returns {resp.status_code}]"
    return (
        f"{url} [DNS: {host} does not resolve, but the droplet serves it fine "
        f"— check the registrar (expired domain / missing NS) or your local resolver cache]"
    )


def check_http(config, conn, config_path):
    urls = [u.strip() for u in config.get("HEALTHCHECK_URLS", "").split(",") if u.strip()]
    if not urls:
        return _skip("HTTP endpoints", "HEALTHCHECK_URLS not set")
    if conn is None:  # dry-run — don't make network calls
        return _skip("HTTP endpoints", "dry-run")
    droplet_ip = config.get("DROPLET_IP", "").strip()
    bad = []
    for url in urls:
        try:
            resp = requests.get(url, timeout=15, allow_redirects=False)
            if resp.status_code >= 400:
                bad.append(f"{url} [{resp.status_code}]")
        except Exception as e:  # noqa: BLE001
            bad.append(_describe_http_failure(url, e, droplet_ip))
    if bad:
        return _fail("HTTP endpoints", "; ".join(bad[:5]))
    return _ok(f"HTTP endpoints ({len(urls)} ok)")


def check_security(config, conn, config_path):
    if not config_path or not Path(config_path).exists():
        return _skip("Security baseline", "no config path")
    from operations.commands.harden import parse_security, _truthy

    sec = parse_security(Path(config_path))
    if not sec:
        return _skip("Security baseline", "no [security] section")
    if conn is None:
        return _skip("Security baseline", "dry-run")
    fails = []
    if "fail2ban" in sec and _truthy(sec["fail2ban"].get("enabled")):
        _, out, _ = conn.run("systemctl is-active fail2ban 2>/dev/null", stream=False)
        if "active" not in out:
            fails.append("fail2ban inactive")
    if "ufw" in sec and _truthy(sec["ufw"].get("enabled")):
        _, out, _ = conn.run("ufw status 2>/dev/null | head -1", stream=False)
        if "active" not in out.lower():
            fails.append("ufw inactive")
    if "secrets" in sec and _truthy(sec["secrets"].get("enabled")):
        mode = sec["secrets"].get("mode", "600")
        dp = config.get("DEPLOY_PATH", "/opt")
        # check the real secret file (ENV_FILE) — not committed .env.example/.envrc (non-secret).
        files = sec["secrets"].get("files") or config.get("ENV_FILE", ".env")
        targets = " ".join(f"{dp}/{f.strip()}" for f in files.replace(",", " ").split() if f.strip())
        _, out, _ = conn.run(f"stat -c '%a' {targets} 2>/dev/null", stream=False)
        modes = [m.strip() for m in out.strip().splitlines() if m.strip()]
        if not modes or any(m != mode for m in modes):
            fails.append(f"env perms {modes or 'none'} != {mode}")
    if fails:
        return _fail("Security baseline", "; ".join(fails))
    return _ok("Security baseline")


# Order used for "run all". Add a check: register here + add a function above.
def check_malware(config, conn, config_path):
    """No suspicious processes / connections inside any container (see `operationsdo droplet scan`)."""
    if conn is None:
        return _skip("No malware in containers", "dry-run")
    res = _scan.analyze(_scan.collect(conn, ["procs", "conns", "host"]), ["procs", "conns", "host"])
    bad = res.get("procs", []) + res.get("conns", []) + res.get("host", [])
    if bad:
        first = bad[0]
        what = first.get("comm") or first.get("proc") or first.get("kind") or "?"
        # HOST-level findings carry no "container" key — indexing it crashed the whole
        # verify with KeyError before any result was rendered, so one host finding hid
        # every other check's outcome.
        where = first.get("container") or first.get("host") or "host"
        reason = first.get("reason", "no reason given")
        return _fail("No malware in containers",
                     f"{len(bad)} finding(s), e.g. [{where}] {what!r}: {reason} — run `operationsdo droplet scan`")
    return _ok("No malware in containers")


def check_nextjs(config, conn, config_path):
    """Every Next.js container is at/above the RSC-RCE (React2Shell) safe floor."""
    if conn is None:
        return _skip("Next.js patched", "dry-run")
    res = _scan.analyze_nextjs(_scan.collect(conn, ["nextjs"]).get("next_raw", ""))
    if not res:
        return _skip("Next.js patched", "no Next.js containers")
    vuln = [r for r in res if r["vulnerable"]]
    if vuln:
        return _fail("Next.js patched", ", ".join(f"{r['container']} ({r['reason']})" for r in vuln[:4]))
    return _ok(f"Next.js patched ({len(res)} container(s))")


from operations.commands.verify_smtp import check_smtp  # noqa: E402

#: Ports a droplet is SUPPOSED to publish to the world. Everything else that
#: Docker binds to 0.0.0.0 is a finding.
DEFAULT_PUBLIC_PORTS = {"22", "80", "443"}

_BINDING = re.compile(r"(?P<host>0\.0\.0\.0|\[::\]|:::):(?P<port>\d+)->")


def check_ports(config, conn, config_path):
    """Is anything published to the world that should not be?

    ``ufw`` does NOT protect a published container port. Docker inserts its own
    rules ahead of ufw's INPUT chain, so a container that binds 0.0.0.0 is
    reachable from the internet no matter what ``ufw status`` says — and
    check_security only asks whether ufw is active.

    That gap is not hypothetical: a CI run on this droplet's own runner left six
    test containers behind for three days, publishing two Postgres, two Redis and
    four MinIO ports to the public internet. Every other check was green
    throughout, because none of them look here.

    Allow extra ports with ``PUBLIC_PORTS=80,443,8080`` in the rc.
    """
    if conn is None:
        return _skip("Published ports")

    allowed = set(DEFAULT_PUBLIC_PORTS)
    extra = (config.get("PUBLIC_PORTS") or "").strip()
    if extra:
        allowed |= {p.strip() for p in extra.replace(";", ",").split(",") if p.strip()}

    _, out, _ = conn.run(
        'docker ps --format "{{.Names}}\t{{.Ports}}"', stream=False)

    unexpected = []
    for line in (out or "").splitlines():
        if "\t" not in line:
            continue
        name, ports = line.split("\t", 1)
        for match in _BINDING.finditer(ports):
            port = match.group("port")
            if port not in allowed:
                unexpected.append(f"{name.strip()}:{port}")

    if unexpected:
        return _fail(
            "Published ports",
            f"reachable from the internet and NOT protected by ufw: "
            f"{', '.join(sorted(set(unexpected)))}. "
            f"Bind them to 127.0.0.1, stop the container, or add the port to "
            f"PUBLIC_PORTS in the rc if it is deliberate."
        )
    return _ok("Published ports", f"only {', '.join(sorted(allowed))} exposed")


CHECKS = {
    "ssh": check_ssh,
    "containers": check_containers,
    "nonroot": check_nonroot,
    "http": check_http,
    "security": check_security,
    "ports": check_ports,
    "malware": check_malware,
    "nextjs": check_nextjs,
    "smtp": check_smtp,
}


def _render(results) -> list:
    failed = []
    for r in results:
        if r.skipped:
            click.echo(f"  {SYM_SKIP} {r.name}" + (f" ({r.message})" if r.message else ""))
        elif r.passed:
            click.echo(f"  {SYM_PASS} {r.name}" + (f" — {r.message}" if r.message else ""))
        else:
            click.echo(f"  {SYM_FAIL} {r.name}" + (f" — {r.message}" if r.message else ""))
            failed.append(r)
    return failed


def run(ctx, checks: list[str]) -> None:
    config = ctx.obj.get("config")
    if config is None:
        raise click.UsageError(f"Config file not found: {ctx.obj.get('_config_path', '.operationsdorc')}")
    validate(config, ["DROPLET_IP", "DROPLET_USER"])

    unknown = [c for c in checks if c not in CHECKS]
    if unknown:
        raise click.UsageError(f"Unknown check(s): {', '.join(unknown)}. Known: {', '.join(CHECKS)}")
    selected = checks or list(CHECKS)

    path = find_config(ctx.obj.get("config_path"), ctx.obj.get("target", "production"))
    click.echo(f"Health check ({config.get('DROPLET_IP', '?')}): {', '.join(selected)}")

    def _run_all(conn):
        return _render([CHECKS[name](config, conn, path) for name in selected])

    if ctx.obj["dry_run"]:
        failed = _run_all(None)
    else:
        with SSHConnection(
            host=config["DROPLET_IP"], user=config["DROPLET_USER"],
            password=config.get("DROPLET_PASSWORD", ""), pkey=load_private_key(config),
            verbose=ctx.obj["verbose"],
        ) as conn:
            failed = _run_all(conn)

    if failed:
        raise click.ClickException(f"Health check failed: {len(failed)} check(s) did not pass.")
    click.echo("All health checks passed.")
