"""Click-context helpers shared by the CLI entry point and the command groups.

They used to live in ``operations.cli``; command modules that needed them had to import
``operations.cli`` from inside a function to dodge the import cycle (cli imports every
command module at the top). Keeping them here lets a command module import them at the
module top like everything else.
"""

from __future__ import annotations

from pathlib import Path

import click

from operations.config import find_config, load_runner
from operations.ssh import SSHConnection, load_private_key


def _require_config(ctx):
    """Return loaded config or raise UsageError if .operationsdorc is missing."""
    config = ctx.obj["config"]
    if config is None:
        path = ctx.obj.get("_config_path", ".operationsdorc")
        raise click.UsageError(f"Config file not found: {path}")
    return config


def _open_ssh(config, dry_run, verbose):
    """Create an SSHConnection from the loaded config dict.

    Uses key auth when a key is configured (DROPLET_SSH_KEY_B64 / _PATH), with the password as a
    fallback during the transition. Works the same locally and in CI (the key travels in the rc).
    """
    return SSHConnection(
        host=config["DROPLET_IP"],
        user=config["DROPLET_USER"],
        password=config.get("DROPLET_PASSWORD", ""),
        pkey=load_private_key(config),
        dry_run=dry_run,
        verbose=verbose,
    )


def _runner_cfg(ctx):
    """The rc's [runner] section, if it has one."""
    path = ctx.obj.get("_config_path") or find_config(
        ctx.obj.get("config_path"), ctx.obj.get("target", "production")
    )
    return load_runner(Path(path)) if path else None
