"""`operationsdo doctor` — is THIS MACHINE ready to run operationsdo, and what to install if not.

`operationsdo health` checks a repo (its rc files, its droplet). `doctor` checks the laptop or CI box the CLI
runs on: Python, PATH, git, ssh, Docker (binary, daemon, compose, buildx), the Postgres client tools, Claude
Code, a DigitalOcean token, the rc's operations.do, and whether a newer operationsdo release exists. Every
missing piece comes with the command that installs it on this OS: macOS (Homebrew), Manjaro/Arch (pacman),
Debian/Ubuntu (apt), Fedora (dnf).

    operationsdo doctor              every check
    operationsdo doctor --offline    skip the two network checks (operations.do, latest release)
    operationsdo doctor --strict     exit 1 on a warning too, not only on a failure

✗ fail (exit 1) = operationsdo cannot work · ⚠ warn = some commands will not work · – not checked.
Secrets are never printed: the DigitalOcean check says only where a token was found.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path

import click

from operations.commands.db_backup import PG_INSTALL_HINTS, find_pg_tool
from operations.commands.rc_health import FAIL, MARK, OK, SKIP, WARN
from operations.commands.update import PUBLIC_REPOSITORY_URL, installed_version, is_newer, latest_release

MINIMUM_PYTHON = (3, 10)

#: OS family → the label PG_INSTALL_HINTS uses for it.
PG_HINT_LABEL = {"macos": "macOS", "arch": "Manjaro/Arch", "debian": "Debian/Ubuntu", "fedora": "Fedora"}

DOCKER_DAEMON_LINUX_FIX = ("sudo systemctl enable --now docker && sudo usermod -aG docker $USER"
                           "  (then log out and back in)")

#: tool → OS family → how to get it. "linux" is the fallback for any Linux family not listed.
INSTALL_HINTS: dict[str, dict[str, str]] = {
    "python": {
        "macos": "brew install python",
        "arch": "sudo pacman -S --needed python",
        "debian": "sudo apt install python3",
        "fedora": "sudo dnf install python3",
    },
    "path": {"any": "pipx ensurepath  (then open a new terminal)"},
    "git": {
        "macos": "brew install git  (or: xcode-select --install)",
        "arch": "sudo pacman -S --needed git",
        "debian": "sudo apt install git",
        "fedora": "sudo dnf install git",
    },
    "ssh": {
        "macos": "ships with macOS",
        "arch": "sudo pacman -S --needed openssh",
        "debian": "sudo apt install openssh-client",
        "fedora": "sudo dnf install openssh-clients",
    },
    "docker": {
        "macos": "install Docker Desktop: https://docs.docker.com/desktop/setup/install/mac-install/",
        "arch": "sudo pacman -S --needed docker docker-compose docker-buildx",
        "debian": "https://docs.docker.com/engine/install/  (docker-ce, docker-compose-plugin, docker-buildx-plugin)",
        "fedora": "https://docs.docker.com/engine/install/fedora/",
        "linux": "https://docs.docker.com/engine/install/",
    },
    "docker-daemon": {"macos": "start Docker Desktop", "linux": DOCKER_DAEMON_LINUX_FIX},
    "compose": {
        "macos": "comes with Docker Desktop",
        "arch": "sudo pacman -S --needed docker-compose",
        "debian": "sudo apt install docker-compose-plugin",
        "fedora": "sudo dnf install docker-compose-plugin",
    },
    "buildx": {
        "macos": "comes with Docker Desktop",
        "arch": "sudo pacman -S --needed docker-buildx",
        "debian": "sudo apt install docker-buildx-plugin",
        "fedora": "sudo dnf install docker-buildx-plugin",
    },
    "claude": {"any": "curl -fsSL https://claude.ai/install.sh | bash"},
}


def os_family(os_release: Path = Path("/etc/os-release"), system_platform: str | None = None) -> str:
    """``macos``, ``arch`` (Manjaro, EndeavourOS, Arch), ``debian`` (Ubuntu, Mint, …), ``fedora``, or ``linux``."""
    system_platform = system_platform or sys.platform
    if system_platform == "darwin":
        return "macos"
    fields: dict[str, str] = {}
    try:
        for line in os_release.read_text().splitlines():
            key, separator, value = line.partition("=")
            if separator:
                fields[key.strip()] = value.strip().strip('"').strip("'").lower()
    except OSError:
        return "linux"
    identifiers = {fields.get("ID", "")} | set(fields.get("ID_LIKE", "").split())
    if identifiers & {"arch", "manjaro", "endeavouros"}:
        return "arch"
    if identifiers & {"debian", "ubuntu"}:
        return "debian"
    if identifiers & {"fedora", "rhel", "centos"}:
        return "fedora"
    return "linux"


def install_hint(tool: str, family: str) -> str:
    if tool == "pg":
        return PG_INSTALL_HINTS.get(PG_HINT_LABEL.get(family, ""), "install the PostgreSQL client tools (psql, pg_dump)")
    hints = INSTALL_HINTS[tool]
    fallback = hints.get("linux") if family != "macos" else None
    return hints.get(family) or fallback or hints.get("any", "")


def _run(command: list[str], timeout: float = 15) -> tuple[int, str]:
    """(exit code, stdout+stderr); 127 when the program is missing, 124 on a timeout."""
    try:
        completed = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError:
        return 127, ""
    except subprocess.TimeoutExpired:
        return 124, "timed out"
    return completed.returncode, (completed.stdout + completed.stderr).strip()


def _first_line(text: str) -> str:
    return text.splitlines()[0].strip() if text else ""


def _check(name: str, level: str, detail: str, fix: str = "") -> dict:
    return {"name": name, "level": level, "detail": detail, "fix": fix}


# ── the checks ───────────────────────────────────────────────────────────────────────────────────

def check_python(family: str) -> dict:
    version = platform.python_version()
    if sys.version_info[:2] < MINIMUM_PYTHON:
        return _check("python", FAIL, f"{version} (needs 3.10+)", install_hint("python", family))
    return _check("python", OK, f"{version} ({sys.executable})")


def check_on_path(family: str) -> dict:
    found = shutil.which("operationsdo")
    if found:
        return _check("operationsdo on PATH", OK, found)
    return _check("operationsdo on PATH", WARN, "not on PATH; it only runs by its full path", install_hint("path", family))


def check_git(family: str) -> dict:
    code, output = _run(["git", "--version"])
    if code != 0:
        return _check("git", FAIL, "not found (installs, `update`, and rc health need it)", install_hint("git", family))
    return _check("git", OK, output)


def check_ssh(family: str) -> dict:
    if not shutil.which("ssh"):
        return _check("ssh", WARN, "not found (`droplet ssh` needs it)", install_hint("ssh", family))
    return _check("ssh", OK, shutil.which("ssh") or "")


def check_docker(family: str) -> list[dict]:
    """Binary, daemon, compose, buildx. Only build/deploy/run need Docker, so each gap is a warning."""
    if not shutil.which("docker"):
        return [_check("docker", WARN, "not found (`stack deploy`, `stack build-push` and `run` need it)",
                       install_hint("docker", family))]
    checks = [_check("docker", OK, _first_line(_run(["docker", "--version"])[1]))]
    code, output = _run(["docker", "info", "--format", "{{.ServerVersion}}"])
    if code == 0:
        checks.append(_check("docker daemon", OK, f"running (server {_first_line(output)})"))
    elif "permission denied" in output.lower():
        checks.append(_check("docker daemon", WARN, "running, but this user may not use it without sudo",
                             "sudo usermod -aG docker $USER  (then log out and back in)"))
    else:
        checks.append(_check("docker daemon", WARN, "not reachable: " + (_first_line(output) or "no answer"),
                             install_hint("docker-daemon", family)))
    code, output = _run(["docker", "compose", "version"])
    checks.append(_check("docker compose", OK, _first_line(output)) if code == 0 else
                  _check("docker compose", WARN, "the compose plugin is missing", install_hint("compose", family)))
    code, output = _run(["docker", "buildx", "version"])
    checks.append(_check("docker buildx", OK, _first_line(output)) if code == 0 else
                  _check("docker buildx", WARN, "missing (`--platform linux/amd64` image builds need it)",
                         install_hint("buildx", family)))
    return checks


def check_postgres_tools(family: str) -> dict:
    missing = [tool for tool in ("psql", "pg_dump") if not find_pg_tool(tool)]
    if missing:
        return _check("postgres client", WARN, f"{', '.join(missing)} not found (only `do databases backup` / "
                      "`restore-check` need them)", install_hint("pg", family))
    return _check("postgres client", OK, find_pg_tool("pg_dump") or "")


def check_claude(family: str) -> dict:
    found = shutil.which("claude")
    if not found:
        return _check("claude", WARN, "Claude Code not found (the operationsdo skills run in it)",
                      install_hint("claude", family))
    code, output = _run(["claude", "--version"], timeout=10)
    return _check("claude", OK, _first_line(output) if code == 0 else found)


def check_digitalocean_token() -> dict:
    from operations.do_client import TOKEN_KEYS, _doctl_config_path, _token_from_doctl
    for key in TOKEN_KEYS:
        if os.environ.get(key, "").strip():
            return _check("digitalocean token", OK, f"found in ${key}")
    if _token_from_doctl():
        return _check("digitalocean token", OK, f"found in doctl's config ({_doctl_config_path()})")
    return _check("digitalocean token", SKIP,
                  f"none (only `do apps` / `do databases` need one: set {TOKEN_KEYS[0]} or `doctl auth init`)")


def check_operations_api(config: dict | None, offline: bool) -> dict:
    if offline:
        return _check("operations.do", SKIP, "--offline")
    api_url = (config or {}).get("OPERATIONS_API_URL", "").strip()
    api_key = (config or {}).get("OPERATIONS_API_KEY", "").strip()
    if not api_url or not api_key:
        return _check("operations.do", SKIP, "no .operationsdorc with OPERATIONS_API_URL + OPERATIONS_API_KEY here")
    from operationsdo_sdk import OperationsdoApiClient
    from operationsdo_sdk.errors import OperationsAuthError
    try:
        OperationsdoApiClient(api_url, api_key, timeout=5, retries=1).health()
    except OperationsAuthError as error:
        # A client-scoped key may not call /sdk/health: "Insufficient scope" still proves the key is known.
        if "scope" in str(error).lower():
            return _check("operations.do", OK, f"{api_url} answers, the rc's key is accepted")
        return _check("operations.do", WARN, f"{api_url} refused the rc's key: {error}",
                      "check OPERATIONS_API_KEY in the rc (`operationsdo client keys`)")
    except Exception as error:  # noqa: BLE001 — any other failure is the answer
        return _check("operations.do", WARN, f"{api_url} did not answer: {type(error).__name__}",
                      "check OPERATIONS_API_URL in the rc and the network")
    return _check("operations.do", OK, f"{api_url} answers, the rc's key works")


def check_latest_release(offline: bool) -> dict:
    current = installed_version()
    if offline:
        return _check("operationsdo version", SKIP, f"{current or 'unknown'} (--offline: not compared)")
    latest = latest_release()
    if not latest:
        return _check("operationsdo version", SKIP, f"{current or 'unknown'} (could not list {PUBLIC_REPOSITORY_URL})")
    if is_newer(latest, current):
        return _check("operationsdo version", WARN, f"{current}, {latest} is available", "operationsdo update")
    return _check("operationsdo version", OK, f"{current or 'unknown'} (latest {latest})")


def run_checks(family: str, config: dict | None, offline: bool) -> list[dict]:
    return [
        check_latest_release(offline),
        check_python(family),
        check_on_path(family),
        check_git(family),
        check_ssh(family),
        *check_docker(family),
        check_postgres_tools(family),
        check_claude(family),
        check_digitalocean_token(),
        check_operations_api(config, offline),
    ]


FAMILY_LABEL = {"macos": "macOS", "arch": "Manjaro/Arch", "debian": "Debian/Ubuntu", "fedora": "Fedora",
                "linux": "Linux"}


@click.command("doctor")
@click.option("--offline", is_flag=True, help="Skip the network checks (operations.do, latest release).")
@click.option("--strict", is_flag=True, help="Exit 1 on a warning too.")
@click.pass_context
def doctor_cmd(ctx, offline: bool, strict: bool) -> None:
    """Is this machine ready for operationsdo? Lists what is missing and how to install it on this OS."""
    family = os_family()
    click.echo(f"operationsdo doctor · {FAMILY_LABEL.get(family, family)} · {platform.machine()}")
    checks = run_checks(family, (ctx.obj or {}).get("config"), offline)
    width = max(len(check["name"]) for check in checks)
    for check in checks:
        click.echo(f"  {MARK[check['level']]} {check['name']:<{width}}  {check['detail']}")
        if check["fix"] and check["level"] in (FAIL, WARN):
            click.echo(f"    {' ' * width}  → {check['fix']}")
    failures = sum(check["level"] == FAIL for check in checks)
    warnings = sum(check["level"] == WARN for check in checks)
    click.echo(f"{failures} failed, {warnings} warnings")
    if failures or (strict and warnings):
        ctx.exit(1)
