"""`operationsdo update` — check for a newer release and install it, like `claude update`.

    operationsdo update              install the latest release (pipx installs only)
    operationsdo update --check      only say whether a newer release exists
    operationsdo update --version v0.45.1    install that release (also a downgrade)

Releases are the `v*` tags of the public repo (https://github.com/pamfilico/operationsdo-cli). They are
listed with `git ls-remote`, which needs `git` and the network but no token and no GitHub API rate limit.

Once a day, an interactive command also says on stderr when a newer release exists (cached in
``$XDG_CACHE_HOME/operationsdo/update-check.json``). There is no notice in CI, when stderr is not a terminal,
or with ``OPERATIONSDO_NO_UPDATE_CHECK=1``. The notice never fails or slows down a command by more than the
two-second `git ls-remote` timeout, and only once a day.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import click

PUBLIC_REPOSITORY_URL = "https://github.com/pamfilico/operationsdo-cli.git"
PACKAGE_NAME = "operationsdo-cli"
SECONDS_BETWEEN_CHECKS = 24 * 60 * 60
NOTICE_TIMEOUT_SECONDS = 2
DISABLE_ENVIRONMENT_VARIABLE = "OPERATIONSDO_NO_UPDATE_CHECK"


def installed_version() -> str | None:
    """The installed operationsdo-cli version, e.g. ``0.45.1``; None when it is not installed as a package."""
    try:
        from importlib.metadata import version
        return version(PACKAGE_NAME)
    except Exception:  # noqa: BLE001
        return None


def parse_version(text: str | None) -> tuple[int, int, int] | None:
    """``v0.45.1`` / ``0.45.1`` → ``(0, 45, 1)``; None for anything else."""
    match = re.fullmatch(r"v?(\d+)\.(\d+)\.(\d+)", (text or "").strip())
    return tuple(int(part) for part in match.groups()) if match else None  # type: ignore[return-value]


def latest_release(timeout: float = 10) -> str | None:
    """The newest ``vX.Y.Z`` tag on the public repo, or None (no git, offline, timeout)."""
    if not shutil.which("git"):
        return None
    try:
        completed = subprocess.run(
            ["git", "ls-remote", "--tags", "--refs", PUBLIC_REPOSITORY_URL, "v*"],
            capture_output=True, text=True, timeout=timeout,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
            # Not the current directory: a broken repo there (a worktree's dangling .git file, a
            # "dubious ownership" checkout) makes even `ls-remote` fail.
            cwd=tempfile.gettempdir(),
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if completed.returncode != 0:
        return None
    tags = [line.rsplit("refs/tags/", 1)[-1] for line in completed.stdout.splitlines() if "refs/tags/" in line]
    releases = [tag for tag in tags if parse_version(tag)]
    return max(releases, key=parse_version) if releases else None


def is_newer(candidate: str | None, current: str | None) -> bool:
    candidate_version, current_version = parse_version(candidate), parse_version(current)
    return bool(candidate_version and current_version and candidate_version > current_version)


def installed_with_pipx() -> bool:
    """True when this interpreter is a pipx venv (``…/pipx/venvs/operationsdo-cli``)."""
    prefix_parts = Path(sys.prefix).parts
    return "venvs" in prefix_parts and any("pipx" in part for part in prefix_parts)


def upgrade_command(tag: str) -> list[str]:
    return ["pipx", "install", "--force", f"git+{PUBLIC_REPOSITORY_URL}@{tag}"]


# ── the once-a-day notice ────────────────────────────────────────────────────────────────────────

def _cache_path() -> Path:
    cache_home = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(cache_home) / "operationsdo" / "update-check.json"


def _read_cache() -> dict:
    try:
        return json.loads(_cache_path().read_text())
    except (OSError, ValueError):
        return {}


def _write_cache(latest: str | None) -> None:
    try:
        path = _cache_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"checked_at": time.time(), "latest": latest}))
    except OSError:
        pass


def notices_enabled() -> bool:
    if os.environ.get(DISABLE_ENVIRONMENT_VARIABLE) or os.environ.get("CI"):
        return False
    try:
        return sys.stderr.isatty()
    except (AttributeError, ValueError):
        return False


def maybe_print_update_notice(invoked_subcommand: str | None) -> None:
    """At most once a day: one stderr line when a newer release exists. Never raises."""
    try:
        if invoked_subcommand in ("update", "doctor") or not notices_enabled():
            return
        cache = _read_cache()
        latest = cache.get("latest")
        if time.time() - float(cache.get("checked_at") or 0) > SECONDS_BETWEEN_CHECKS:
            latest = latest_release(timeout=NOTICE_TIMEOUT_SECONDS)
            _write_cache(latest)
        current = installed_version()
        if is_newer(latest, current):
            click.echo(click.style(
                f"operationsdo {latest} is available (you have {current}). Run `operationsdo update`.",
                fg="yellow"), err=True)
    except Exception:  # noqa: BLE001 — a notice must never break the command it rides on
        return


# ── the command ──────────────────────────────────────────────────────────────────────────────────

@click.command("update")
@click.option("--check", "check_only", is_flag=True, help="Only say whether a newer release exists.")
@click.option("--version", "requested_tag", default=None, metavar="vX.Y.Z",
              help="Install this release instead of the latest (also downgrades).")
def update_cmd(check_only: bool, requested_tag: str | None) -> None:
    """Check for a newer operationsdo release and install it (like `claude update`)."""
    current = installed_version()
    if requested_tag:
        if not parse_version(requested_tag):
            raise click.UsageError(f"--version wants a release tag like v0.45.1, not {requested_tag!r}")
        target = requested_tag if requested_tag.startswith("v") else f"v{requested_tag}"
    else:
        target = latest_release()
        if not target:
            raise click.ClickException(
                f"Could not list releases from {PUBLIC_REPOSITORY_URL} (needs git and the network).")
        _write_cache(target)

    click.echo(f"installed: {current or 'unknown'}   latest: {target}")
    if not requested_tag and not is_newer(target, current):
        click.echo("operationsdo is up to date.")
        return
    command = upgrade_command(target)
    if check_only:
        click.echo(f"Update available. Run `operationsdo update` (or: {' '.join(command)}).")
        return
    if not installed_with_pipx() or not shutil.which("pipx"):
        raise click.ClickException(
            "This operationsdo was not installed with pipx, so it cannot update itself.\n"
            f"Install it the supported way:  {' '.join(command)}\n"
            "or, in CI, pin the version in the job that installs it.")
    click.echo(f"$ {' '.join(command)}")
    completed = subprocess.run(command)
    if completed.returncode != 0:
        raise click.ClickException(f"pipx failed (exit {completed.returncode}); nothing was changed.")
    click.echo(f"operationsdo is now {target}. Run `operationsdo doctor` to check this machine.")
