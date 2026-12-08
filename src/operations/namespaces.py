"""Noun-first command namespaces, with every old flat name kept working.

The CLI grew as ~60 top-level verbs (`operationsdo verify`, `operationsdo sync`, `operationsdo ping`) that never
said WHAT they act on. They now live under a noun:

    operationsdo droplet verify     the rc's droplet: health, access, hardening, logs
    operationsdo stack deploy       the app's compose stack on that droplet
    operationsdo gitlab ci-vars     the project's GitLab side
    operationsdo rc describe        the rc itself
    operationsdo api health         the operations.do API
    operationsdo do databases list  DigitalOcean resources: machines, snapshots, databases,
                                    redis, spaces, dns, apps, appspec (0.36.0)
    operationsdo app logs           one app by its operations.do identity (was `digitalocean`)

BACKWARDS COMPATIBLE: each old flat name is still registered — as a hidden alias of the
very same Command (same params, same callback), so rcs, CI jobs and skills that say
`operationsdo verify` keep working unchanged. Using an old name prints one line to stderr naming
the new path; set OPERATIONSDO_NO_RENAME_HINT=1 to silence it.

`operationsdo` is the name; `ops` is the old one and still installed (pyproject.toml).
"""

from __future__ import annotations

import copy
import os

import click

#: group -> [(old flat name, new name inside the group)]
NAMESPACES: dict[str, list[tuple[str, str]]] = {
    "droplet": [
        ("verify", "verify"),
        ("ping", "ping"),
        ("status", "status"),
        ("capacity", "capacity"),
        ("ssh", "ssh"),
        ("exec", "exec"),
        ("logs", "logs"),
        ("setup", "setup"),
        ("setup-key", "setup-key"),
        ("harden", "harden"),
        ("scan", "scan"),
        ("block-ip", "block-ip"),
        ("ssh-password", "ssh-password"),
        ("rotate-key", "rotate-key"),
        ("registry-login", "registry-login"),
        ("check-docker", "check-docker"),
        ("certs", "certs"),
        ("find-certs", "find-certs"),
        ("reclaim", "reclaim"),
        ("cleanup", "cleanup"),
        ("preflight", "preflight"),
    ],
    "stack": [
        ("deploy", "deploy"),
        ("restart", "restart"),
        ("start", "start"),
        ("sync", "sync"),
        ("upload-env", "upload-env"),
        ("rollback", "rollback"),
        ("release", "release"),
        ("build-push", "build-push"),
        ("transfer-images", "transfer-images"),
        ("rotate-env", "rotate-env"),
    ],
    "gitlab": [
        ("ci-vars", "ci-vars"),
        ("upsert-var", "upsert-var"),
        ("compare-var", "compare-var"),
        ("mask-vars", "mask-vars"),
        ("protect-branch", "protect-branch"),
        ("schedule-security", "schedule-security"),
        ("check-repo", "check-repo"),
        ("init", "init"),
    ],
    "rc": [
        ("describe", "describe"),
    ],
    "api": [
        ("api-health", "health"),
        ("api-droplets", "droplets"),
    ],
    # 0.36.0: every DigitalOcean resource group lives under `do` (provider first, so a future
    # `aws` group sits beside it). `do` already holds machines + snapshots.
    "do": [
        ("db", "databases"),
        ("redis", "redis"),
        ("spaces", "spaces"),
        ("dns", "dns"),
        ("apps", "apps"),
        ("appspec", "appspec"),
    ],
}

#: top-level renames: old name -> new top-level name (same command, old name kept hidden)
RENAMES: dict[str, str] = {
    # `digitalocean` (one app by its operations.do identity) sat next to `do` (the DO account)
    # and read as the same thing. It is about an APP, so it is called that.
    "digitalocean": "app",
}

#: renames inside a group: (group path as moved, old sub-name, new sub-name)
SUB_RENAMES: list[tuple[tuple[str, ...], str, str]] = [
    # `do databases databases` stuttered: the databases inside one cluster are `dbs`.
    (("do", "databases"), "databases", "dbs"),
]

GROUP_HELP = {
    "stack": "The app's compose stack on its droplet: deploy, restart, sync, upload-env, rollback.",
    "api": "The operations.do API itself: health, droplets it knows about.",
}


def new_path(old: str) -> str | None:
    """`verify` -> `droplet verify`, `db` -> `do databases`; None if `old` was not moved."""
    for group, moves in NAMESPACES.items():
        for o, n in moves:
            if o == old:
                return f"{group} {n}"
    return RENAMES.get(old)


def _legacy_alias(cmd: click.Command, old: str, new: str) -> click.Command:
    """A hidden copy of `cmd` under its old flat name that hints at the new path."""
    alias = copy.copy(cmd)
    alias.name = old
    alias.hidden = True
    alias.deprecated = False  # click's own banner says "deprecated"; this name is merely old
    original_invoke = cmd.invoke

    def invoke(ctx: click.Context):
        if not os.environ.get("OPERATIONSDO_NO_RENAME_HINT"):
            click.echo(f"note: `{old}` is now `operationsdo {new}` (the old name still works)", err=True)
        return original_invoke(ctx)

    alias.invoke = invoke  # type: ignore[method-assign]
    return alias


def install(cli: click.Group) -> None:
    """Move the flat commands under their nouns; keep the old names as hidden aliases.

    Called once, after every command has been registered on `cli`.
    """
    for group_name, moves in NAMESPACES.items():
        group = cli.commands.get(group_name)
        if group is None:
            group = click.Group(group_name, help=GROUP_HELP.get(group_name))
            cli.add_command(group)
        if not isinstance(group, click.Group):
            raise RuntimeError(f"`{group_name}` is a command, not a group — cannot namespace under it")
        for old, new in moves:
            cmd = cli.commands.get(old)
            if cmd is None:
                raise RuntimeError(f"namespaces: no top-level command `{old}` to move under `{group_name}`")
            if new in group.commands and group.commands[new] is not cmd:
                raise RuntimeError(f"namespaces: `{group_name} {new}` already exists")
            group.add_command(cmd, new)
            cli.commands[old] = _legacy_alias(cmd, old, f"{group_name} {new}")

    for old, new in RENAMES.items():
        cmd = cli.commands.get(old)
        if cmd is None:
            raise RuntimeError(f"namespaces: no top-level command `{old}` to rename to `{new}`")
        if new in cli.commands and cli.commands[new] is not cmd:
            raise RuntimeError(f"namespaces: `{new}` already exists")
        cli.add_command(cmd, new)
        cli.commands[old] = _legacy_alias(cmd, old, new)

    for path, old, new in SUB_RENAMES:
        group: click.Command = cli
        for part in path:
            group = group.commands[part]  # type: ignore[attr-defined]
        if not isinstance(group, click.Group) or old not in group.commands:
            raise RuntimeError(f"namespaces: no `{' '.join(path)} {old}` to rename")
        cmd = group.commands[old]
        group.add_command(cmd, new)
        group.commands[old] = _legacy_alias(cmd, old, f"{' '.join(path)} {new}")
