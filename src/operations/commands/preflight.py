"""Mandatory preflight checks for build-push and deploy commands."""

import subprocess
import time
from pathlib import Path

import click
import requests

from operations import gitlab_access

from operations.api_client import OpsApiClient
from operations.config import find_config, load_config, load_images
from operations.deploy_timing import enabled as timing_enabled, event as timing_event
from operations.ssh import trust_on_first_use
from operations.dns_logic import (
    ensure_caddy_records,
    expected_caddy_a_records,
    dns_zone,
    fetch_domain_records,
    format_caddy_routing_summary,
    verify_caddy_records,
)

# Symbols for output
SYM_PASS = "\u2713"
SYM_FAIL = "\u2717"
SYM_SKIP = "\u2298"


class CheckResult:
    """Result of a single preflight check."""

    def __init__(self, name: str, passed: bool, message: str = "", skipped: bool = False):
        self.name = name
        self.passed = passed
        self.message = message
        self.skipped = skipped


def _result(name, passed, message=""):
    return CheckResult(name, passed, message)


def _skip(name, message=""):
    return CheckResult(name, passed=True, message=message, skipped=True)


# ---------------------------------------------------------------------------
# Individual check functions
# ---------------------------------------------------------------------------


def check_config_file(config, **kw):
    """Check that .operationsdorc exists and parsed successfully."""
    # If we got here, config was already loaded — the CLI group handles this.
    # But verify it has at least one key.
    if config:
        return _result("Config file (.operationsdorc)", True)
    return _result("Config file (.operationsdorc)", False, "Config is empty")


def check_compose_file(config, **kw):
    """Check that the compose file is configured and exists locally or on droplet."""
    registry = kw.get("registry", False)
    key = "COMPOSE_FILE_REGISTRY" if registry else "COMPOSE_FILE"
    filename = config.get(key, "")
    if not filename:
        return _result(f"Compose file ({key})", False, f"{key} not set in config")
    path = Path.cwd() / filename
    if path.exists():
        return _result(f"Compose file ({filename})", True)
    return _result(f"Compose file ({filename})", False, f"File not found: {path}")


def check_dockerfiles(config, **kw):
    """Check that Dockerfiles for all services exist (reads from [images] section)."""
    cwd = Path.cwd()
    config_path = kw.get("config_path")
    target = kw.get("target", "production")
    rc_path = Path(config_path) if config_path else cwd / ".operationsdorc"

    images = load_images(rc_path, target)
    if images is None:
        return _result("Dockerfiles exist", False, "No [images] section in .operationsdorc")

    found = []
    missing = []
    for service, spec in images.items():
        dockerfile = spec["dockerfile"]
        if (cwd / dockerfile).exists():
            found.append(dockerfile)
        else:
            missing.append(f"{service} ({dockerfile})")
    if not missing:
        return _result(f"Dockerfiles exist ({len(found)})", True)
    return _result("Dockerfiles exist", False, f"Missing: {', '.join(missing)}")


def check_docker_running(config, **kw):
    """Check that Docker is running locally."""
    dry_run = kw.get("dry_run", False)
    if dry_run:
        return _skip("Docker running locally", "dry-run")
    try:
        result = subprocess.run(
            ["docker", "info"], capture_output=True, text=True, timeout=10,
        )
        if result.returncode == 0:
            return _result("Docker running locally", True)
        return _result("Docker running locally", False, "docker info failed")
    except FileNotFoundError:
        return _result("Docker running locally", False, "docker not found on PATH")
    except subprocess.TimeoutExpired:
        return _result("Docker running locally", False, "docker info timed out")


def check_registry_auth(config, **kw):
    """Check that registry credentials are configured."""
    token = config.get("GITLAB_TOKEN", "")
    user = config.get("GITLAB_REGISTRY_USER", "")
    if token and user:
        return _result("Registry credentials", True)
    if not token and gitlab_access.has_access(config):
        return _result("Registry credentials (operations.do deploy token)", True)
    missing = []
    if not token:
        missing.append("GITLAB_TOKEN")
    if not user:
        missing.append("GITLAB_REGISTRY_USER")
    return _result("Registry credentials", False, f"Missing: {', '.join(missing)}")


def check_ssh_connect(config, **kw):
    """Check SSH connectivity to the droplet.

    Uses the deploy's own SSH factory when given (key auth from DROPLET_SSH_KEY_PATH/_B64, the same path
    the deploy takes). A hardened droplet refuses passwords, so a password-only probe failed there
    while the deploy itself connected fine (an app, 2026-12-05).
    """
    dry_run = kw.get("dry_run", False)
    host = config.get("DROPLET_IP", "")
    user = config.get("DROPLET_USER", "")
    password = config.get("DROPLET_PASSWORD", "")
    has_key = bool(config.get("DROPLET_SSH_KEY_PATH") or config.get("DROPLET_SSH_KEY_B64"))
    if not host or not user or not (password or has_key):
        return _result("SSH connection", False,
                       "Missing DROPLET_IP, DROPLET_USER, or a credential (DROPLET_SSH_KEY_PATH/_B64 or DROPLET_PASSWORD)")
    if dry_run:
        return _skip("SSH connection", "dry-run")
    ssh_factory = kw.get("ssh_factory")
    if ssh_factory:
        try:
            with ssh_factory() as conn:
                rc, _, _ = conn.run("echo ok", stream=False)
            return _result(f"SSH connection ({host})", rc == 0, "" if rc == 0 else f"exit {rc}")
        except Exception as e:
            return _result(f"SSH connection ({host})", False, str(e))
    if not password:
        return _skip("SSH connection", "key auth: checked by the deploy's own connection")
    try:
        import paramiko

        client = paramiko.SSHClient()
        trust_on_first_use(client)
        client.connect(hostname=host, username=user, password=password, timeout=10)
        stdin, stdout, stderr = client.exec_command("echo ok")
        stdout.read()
        client.close()
        return _result(f"SSH connection ({host})", True)
    except Exception as e:
        return _result(f"SSH connection ({host})", False, str(e))


def check_docker_on_droplet(config, **kw):
    """Check Docker and Docker Compose on the droplet."""
    dry_run = kw.get("dry_run", False)
    ssh_factory = kw.get("ssh_factory")
    if dry_run:
        return _skip("Docker on droplet", "dry-run")
    if not ssh_factory:
        return _skip("Docker on droplet", "no SSH factory provided")
    try:
        ssh = ssh_factory()
        with ssh as conn:
            rc_d, _, _ = conn.run("docker --version", stream=False)
            rc_c, _, _ = conn.run("docker compose version", stream=False)
        if rc_d != 0:
            return _result("Docker on droplet", False, "Docker not installed")
        if rc_c != 0:
            return _result("Docker on droplet", False, "Docker Compose not installed")
        return _result("Docker on droplet", True)
    except Exception as e:
        return _result("Docker on droplet", False, str(e))


def check_repo_accessible(config, **kw):
    """Check that the GitLab repo is accessible via git ls-remote."""
    dry_run = kw.get("dry_run", False)
    repo_url = config.get("GITLAB_REPO_URL", "")
    if not repo_url:
        return _result("Repository accessible", False, "GITLAB_REPO_URL not set")
    if dry_run:
        return _skip("Repository accessible", "dry-run")
    try:
        cred = (gitlab_access.machine_credential(config, "check")
                if gitlab_access.has_access(config) else None)
    except click.ClickException as e:
        return _result("Repository accessible", False, e.message)
    auth_url = gitlab_access.git_url(repo_url, cred)
    try:
        result = subprocess.run(
            ["git", "ls-remote", "--exit-code", auth_url, "HEAD"],
            capture_output=True, text=True, timeout=15,
        )
        if result.returncode == 0:
            return _result("Repository accessible", True)
        return _result("Repository accessible", False, result.stderr.strip() or "git ls-remote failed")
    except subprocess.TimeoutExpired:
        return _result("Repository accessible", False, "git ls-remote timed out")
    except FileNotFoundError:
        return _result("Repository accessible", False, "git not found on PATH")


def _client_scoped_403(config, status_code) -> bool:
    """A client-scoped key (OPERATIONS_CLIENT_ID set) is refused the account-wide /sdk/* routes by
    design; that is not a deploy problem."""
    return status_code == 403 and bool((config.get("OPERATIONS_CLIENT_ID") or "").strip())


def check_api_health(config, **kw):
    """Check API health endpoint."""
    api_key = config.get("OPERATIONS_API_KEY", "")
    api_url = config.get("OPERATIONS_API_URL", "")
    if not api_key or not api_url:
        return _skip("API health", "OPERATIONS_API_KEY not configured")
    dry_run = kw.get("dry_run", False)
    if dry_run:
        return _skip("API health", "dry-run")
    try:
        resp = requests.get(
            f"{api_url.rstrip('/')}/api/v1/sdk/health",
            headers={"X-API-Key": api_key},
            timeout=10,
        )
        if resp.status_code == 200:
            return _result("API health", True)
        if _client_scoped_403(config, resp.status_code):
            return _skip("API health", "client-scoped key: account /sdk route out of scope")
        return _result("API health", False, f"HTTP {resp.status_code}")
    except requests.ConnectionError as e:
        return _result("API health", False, f"Connection error: {e}")
    except requests.Timeout:
        return _result("API health", False, "Request timed out")


def check_api_deploy_status(config, **kw):
    """Check API deploy status endpoint."""
    api_key = config.get("OPERATIONS_API_KEY", "")
    api_url = config.get("OPERATIONS_API_URL", "")
    if not api_key or not api_url:
        return _skip("API deploy status", "OPERATIONS_API_KEY not configured")
    dry_run = kw.get("dry_run", False)
    if dry_run:
        return _skip("API deploy status", "dry-run")
    try:
        resp = requests.get(
            f"{api_url.rstrip('/')}/api/v1/sdk/deploy/status",
            headers={"X-API-Key": api_key},
            timeout=10,
        )
        if _client_scoped_403(config, resp.status_code):
            return _skip("API deploy status", "client-scoped key: account /sdk route out of scope")
        if resp.status_code != 200:
            return _result("API deploy status", False, f"HTTP {resp.status_code}")
        data = resp.json()
        # Check that database is connected
        db_status = data.get("data", data).get("database", "")
        if db_status == "connected":
            return _result("API deploy status (DB connected)", True)
        return _result("API deploy status", False, f"database: {db_status}")
    except requests.ConnectionError as e:
        return _result("API deploy status", False, f"Connection error: {e}")
    except requests.Timeout:
        return _result("API deploy status", False, "Request timed out")


def _ops_api_client(config) -> OpsApiClient | None:
    api_key = config.get("OPERATIONS_API_KEY", "")
    api_url = config.get("OPERATIONS_API_URL", "")
    if api_key and api_url:
        return OpsApiClient(api_url, api_key)
    return None


def _dns_client(config):
    """The same DNS client the `dns` commands use: an rc that names its client goes through the per-client
    routes (``/sdk/dns/clients/<client>/…``, the key's ``client:<slug>:dns:<name>:read`` grant), an rc without
    one through the account routes. Preflight used the account route for every rc, so a client-scoped key got
    403 "Insufficient scope" and CI had to run `deploy --skip-preflight` (an app, 2026-12-05)."""
    if not (config.get("OPERATIONS_API_KEY") or "").strip() or not (config.get("OPERATIONS_API_URL") or "").strip():
        return None
    from operations.commands.dns import _DnsClient
    return _DnsClient(config)


def check_dns_authoritative(config, **kw):
    """Fetch DNS from operations.do and verify Caddy A records match DROPLET_IP."""
    droplet_ip = config.get("DROPLET_IP", "")
    root_domain = config.get("ROOT_DOMAIN", "")
    if not droplet_ip:
        return _skip("DNS authoritative (operations.do)", "DROPLET_IP not configured")
    if not root_domain:
        return _skip("DNS authoritative (operations.do)", "ROOT_DOMAIN not configured")

    client = _dns_client(config)
    if client is None:
        return _skip("DNS authoritative (operations.do)", "OPERATIONS_API_KEY not configured")

    dry_run = kw.get("dry_run", False)
    configure_dns = kw.get("configure_dns", False)
    fix_wrong = kw.get("fix_wrong_dns", False)
    verbose = kw.get("verbose", False)

    try:
        expected = expected_caddy_a_records(config)
    except ValueError as e:
        return _result("DNS authoritative (operations.do)", False, str(e))
    if not expected:
        return _result("DNS authoritative (operations.do)", False, "Could not derive expected records")
    zone = dns_zone(config)

    try:
        existing = fetch_domain_records(client, zone)
        issues = verify_caddy_records(existing, expected)

        if issues and configure_dns:
            missing = [i for i in issues if i.kind == "missing"]
            wrong = [i for i in issues if i.kind == "wrong_ip"]
            if missing or (wrong and fix_wrong):
                actions = ensure_caddy_records(
                    client,
                    zone,
                    expected,
                    dry_run=dry_run,
                    fix_wrong=fix_wrong,
                )
                for action in actions:
                    if verbose or configure_dns:
                        click.echo(f"    DNS configure: {action}")
                if not dry_run and actions:
                    existing = fetch_domain_records(client, zone)
                    issues = verify_caddy_records(existing, expected)

        if issues:
            parts = []
            for issue in issues:
                if issue.kind == "missing":
                    parts.append(f"A {issue.name} missing (need {issue.expected} for {issue.host})")
                else:
                    parts.append(
                        f"A {issue.name} → {issue.actual} (expected {issue.expected} for {issue.host})"
                    )
            hint = "Run: operationsdo do dns configure"
            if not configure_dns:
                hint += "  (or operationsdo droplet preflight --configure-dns)"
            return _result(
                "DNS authoritative (operations.do)",
                False,
                "; ".join(parts) + f" — {hint}",
            )

        hosts = format_caddy_routing_summary(config)
        return _result(f"DNS authoritative ({hosts} → {droplet_ip})", True)

    except click.ClickException as e:
        return _result("DNS authoritative (operations.do)", False, str(e))
    except Exception as e:
        return _result("DNS authoritative (operations.do)", False, str(e))


def check_dns_public(config, **kw):
    """Check public DNS resolution (system resolver). Warn-only if authoritative passed."""
    import socket as sock_mod

    droplet_ip = config.get("DROPLET_IP", "")
    if not droplet_ip:
        return _skip("DNS public resolver", "DROPLET_IP not configured")

    root_domain = config.get("ROOT_DOMAIN", "")
    if not root_domain:
        return _skip("DNS public resolver", "ROOT_DOMAIN not configured")

    routing_mode = config.get("ROUTING_MODE", "subdomain").lower()
    if routing_mode == "path":
        domains = [root_domain]
    else:
        domains = [root_domain, f"api.{root_domain}"]

    dry_run = kw.get("dry_run", False)
    if dry_run:
        return _skip("DNS public resolver", "dry-run")

    authoritative_ok = kw.get("_dns_authoritative_ok", False)

    mismatches = []
    for host in domains:
        try:
            resolved = sock_mod.gethostbyname(host)
            if resolved != droplet_ip:
                mismatches.append(f"{host} → {resolved} (expected {droplet_ip})")
        except sock_mod.gaierror as e:
            mismatches.append(f"{host} → DNS lookup failed: {e}")

    if mismatches:
        if authoritative_ok:
            return CheckResult(
                "DNS public resolver (propagation)",
                True,
                "not propagated locally yet: " + "; ".join(mismatches),
                skipped=False,
            )
        return _result("DNS public resolver", False, "; ".join(mismatches))

    return _result(f"DNS public resolver ({', '.join(domains)})", True)


def check_dns_domains(config, **kw):
    """Run authoritative DNS check then public resolver check."""
    auth = check_dns_authoritative(config, **kw)
    kw["_dns_authoritative_ok"] = auth.passed and not auth.skipped
    public = check_dns_public(config, **kw)

    if not auth.passed and not auth.skipped:
        return auth
    if not public.passed and not public.skipped:
        return public
    if public.message and auth.passed:
        return CheckResult(public.name, True, public.message)
    if auth.passed and not auth.skipped:
        return auth
    return public


# ---------------------------------------------------------------------------
# Check registry — maps check name strings to functions
# ---------------------------------------------------------------------------

CHECK_REGISTRY = {
    "config_file": check_config_file,
    "compose_file": check_compose_file,
    "dockerfiles": check_dockerfiles,
    "docker_running": check_docker_running,
    "registry_auth": check_registry_auth,
    "ssh_connect": check_ssh_connect,
    "docker_on_droplet": check_docker_on_droplet,
    "repo_accessible": check_repo_accessible,
    "api_health": check_api_health,
    "api_deploy_status": check_api_deploy_status,
    "dns_domains": check_dns_domains,
}

BUILD_CHECKS = [
    "config_file", "compose_file", "dockerfiles",
    "docker_running", "registry_auth",
    "api_health", "dns_domains",
]

DEPLOY_CHECKS = [
    "config_file", "compose_file",
    "ssh_connect", "docker_on_droplet", "repo_accessible",
    "api_health", "api_deploy_status", "dns_domains",
]

ALL_CHECKS = list(dict.fromkeys(BUILD_CHECKS + DEPLOY_CHECKS))


# ---------------------------------------------------------------------------
# Main runner
# ---------------------------------------------------------------------------


def run_preflight(config, checks, dry_run=False, verbose=False, **kw):
    """Run a list of preflight checks. Raises click.ClickException on failure.

    Parameters
    ----------
    config : dict
        The loaded .operationsdorc config.
    checks : list[str]
        Check names from CHECK_REGISTRY.
    dry_run : bool
        If True, skip checks that require network/SSH.
    verbose : bool
        Show extra output.
    **kw : dict
        Extra keyword args passed to individual checks (e.g. ssh_factory, registry).
    """
    click.echo("Preflight checks:")
    kw["dry_run"] = dry_run
    kw["verbose"] = verbose

    failed = []
    for check_name in checks:
        fn = CHECK_REGISTRY.get(check_name)
        if fn is None:
            click.echo(f"  {SYM_FAIL} Unknown check: {check_name}")
            failed.append(CheckResult(check_name, False, "Unknown check"))
            continue

        t0 = time.perf_counter()
        result = fn(config, **kw)
        if timing_enabled():
            elapsed_ms = round((time.perf_counter() - t0) * 1000, 1)
            timing_event(
                f"preflight_{check_name}",
                "check_complete",
                check=check_name,
                elapsed_ms=elapsed_ms,
                passed=result.passed,
                skipped=result.skipped,
            )
        if result.skipped:
            msg = f"  {SYM_SKIP} {result.name}"
            if result.message:
                msg += f" ({result.message})"
            click.echo(msg)
        elif result.passed:
            msg = f"  {SYM_PASS} {result.name}"
            if result.message:
                msg += f" \u2014 {result.message}"
            click.echo(msg)
        else:
            msg = f"  {SYM_FAIL} {result.name}"
            if result.message:
                msg += f" \u2014 {result.message}"
            click.echo(msg)
            failed.append(result)

    if failed:
        click.echo("Aborting.")
        raise click.ClickException(
            f"Preflight failed: {len(failed)} check(s) did not pass."
        )
    click.echo("All checks passed.\n")
