"""``operationsdo rc`` — inspect and stamp ``.operationsdorc`` files themselves.

An rc started life as one thing: the credentials and paths ``operationsdo stack deploy`` needs
to push containers to a droplet. That made two assumptions so completely that
neither was ever written down — that the app is deployed to a droplet, and that
the file's shape is whatever the current CLI happens to expect.

Both are now false often enough to matter. Some apps are inventoried without
being deployed by operationsdo at all; the monorepo apps here share one droplet, or none.
So an rc gained a declared ``RC_VERSION`` and a ``DEPLOYMENT`` mode, and a
descriptive ``[app]`` block for the things that are true about an app regardless
of how it ships.

Nothing breaks in the meantime. An rc with no ``RC_VERSION`` reads as 0.1 — the
old shape, exactly as it behaves today — and ``operationsdo rc stamp`` writes the version
in without touching anything else when you want to move one forward.

    operationsdo rc show                      # version, mode, app block, key inventory
    operationsdo rc show -c path/to.rc
    operationsdo rc stamp                     # add RC_VERSION if missing (idempotent)
    operationsdo rc list devops/operationsdo  # every rc under a directory, with versions
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import click

from operations.config import (
    ABSENT_TYPES,
    DEPLOYMENT_MODES,
    LOCAL_ONLY_KEYS,
    RC_VERSION_CURRENT,
    deployment_mode,
    load_app,
    load_config,
    load_key_sections,
    load_images,
    rc_version,
)

#: Keys whose values must never be printed, even truncated. An rc's whole
#: problem is that it is full of credentials; `operationsdo rc show` is an inventory of
#: WHICH keys exist, never of what they are set to.
_SECRET_HINTS = ("TOKEN", "PASSWORD", "SECRET", "KEY", "PAT", "CREDENTIAL", "URI", "DSN")


def _redact_uri(uri: str | None) -> str:
    """A connection URI safe to print — host and scheme only."""
    if not uri:
        return "—"
    return re.sub(r"//([^:/@]+):[^@]*@", r"//\1:***@", uri)


def _is_secret(key: str) -> bool:
    """Whether a key's value is credential-shaped and must stay hidden."""
    return any(hint in key.upper() for hint in _SECRET_HINTS)


@click.group("rc")
def rc_group():
    """Inspect and version .operationsdorc files."""


@rc_group.command("show")
@click.option("--rc", "rc_path", default=None, type=click.Path(path_type=Path),
              help="Path to the rc (defaults to the one -c/--config resolved).")
@click.option("--target", default="production", show_default=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def show(ctx, rc_path, target, as_json):
    """Summarise an rc: version, deployment mode, [app] block, keys present.

    Values are never printed — an rc is mostly credentials, and the useful
    question is which keys it carries, not what they are set to.
    """
    path = rc_path or Path(ctx.obj.get("_config_path") or ".operationsdorc")
    if not path.exists():
        raise click.ClickException(f"No rc at {path}.")
    config = load_config(path, target)

    version = rc_version(config)
    mode = deployment_mode(config)
    app = load_app(path) or {}
    images = load_images(path, target) or {}

    keys = sorted(config)
    app_env = [k for k in keys if k not in LOCAL_ONLY_KEYS]
    secrets = [k for k in app_env if _is_secret(k)]

    if as_json:
        click.echo(json.dumps({
            "path": str(path), "target": target,
            "rc_version": version, "deployment": mode,
            "app": app, "images": sorted(images),
            "queue": load_key_sections(path, config)["queue"],
            "cache": load_key_sections(path, config)["cache"],
            "keys": {"total": len(keys), "app_env": len(app_env), "secret": len(secrets)},
            "app_env_keys": app_env,
        }, indent=2))
        return

    click.echo(f"{path}  (target: {target})")
    stamped = "declared" if config.get("RC_VERSION") else "assumed — run `operationsdo rc stamp`"
    click.echo(f"  rc version   {version}   ({stamped})")
    click.echo(f"  deployment   {mode}"
               + ("" if config.get("DEPLOYMENT") else "   (inferred from DROPLET_IP)"))

    if mode != "droplet":
        click.echo(click.style(
            "               SSH commands (deploy, sync, harden, verify) do not "
            "apply to this rc.", fg="yellow"))

    if app:
        click.echo("\n  [app]")
        for key in sorted(app):
            click.echo(f"    {key:14s} {app[key]}")
    else:
        click.echo("\n  [app]        absent — add one to describe what this app is")

    if images:
        click.echo(f"\n  [images]     {', '.join(sorted(images))}")

    sections = load_key_sections(path, config)
    for name in ("queue", "cache"):
        block = sections[name]
        if not block["declared"]:
            click.echo(f"\n  [{name}]      absent — this keyspace is unattributed")
            continue
        kind = block["type"]
        click.echo(f"\n  [{name}]      type={kind}"
                   + ("" if block["scannable"] or kind in ABSENT_TYPES
                      else "  (not a keyspace — cannot be scanned)"))
        if kind in ABSENT_TYPES:
            click.echo(f"    none — the app has no {name}, so no key on any Redis is its")
            continue
        if block["uri"]:
            click.echo(f"    on {_redact_uri(block['uri'])}")
        if not block["entries"]:
            click.echo("    type declared, patterns not yet derived")
            continue
        for entry in block["entries"]:
            where = entry["environment"] or "all"
            click.echo(f"    {where:12s} {entry['role']:16s} {entry['pattern']}")

    click.echo(f"\n  keys         {len(keys)} total · {len(app_env)} application env"
               f" · {len(secrets)} credential-shaped")
    click.echo("               (values are never printed)")


@rc_group.command("stamp")
@click.option("--rc", "rc_path", default=None, type=click.Path(path_type=Path))
@click.option("--version", "version", default=RC_VERSION_CURRENT, show_default=True,
              help="Version to write.")
@click.option("--deployment", default=None, type=click.Choice(DEPLOYMENT_MODES),
              help="Also declare the deployment mode explicitly.")
@click.option("--force", is_flag=True, help="Overwrite an RC_VERSION that is already set.")
@click.pass_context
def stamp(ctx, rc_path, version, deployment, force):
    """Write RC_VERSION into an rc that has none.

    Idempotent, and surgical: it inserts one or two lines into the existing
    ``[DEFAULT]`` block (or the top of a bare KEY=VALUE file) and rewrites
    nothing else. An rc is hand-maintained and full of comments that matter, so
    round-tripping it through configparser — which would drop every comment and
    reorder every key — is not an acceptable way to add a line.
    """
    path = rc_path or Path(ctx.obj.get("_config_path") or ".operationsdorc")
    if not path.exists():
        raise click.ClickException(f"No rc at {path}.")

    raw = path.read_text(encoding="utf-8")
    lines = raw.splitlines()
    existing = next(
        (line for line in lines if line.strip().upper().startswith("RC_VERSION")), None
    )
    if existing and not force:
        click.echo(f"{path} already declares {existing.strip()}. Nothing to do.")
        return

    additions = [f"RC_VERSION = {version}"]
    if deployment:
        additions.append(f"DEPLOYMENT = {deployment}")

    if existing:
        lines = [line for line in lines
                 if not line.strip().upper().startswith(("RC_VERSION", "DEPLOYMENT"))]

    # Insert just after [DEFAULT] when there is one, else at the very top —
    # a key before any section header belongs to the implicit default anyway.
    index = next(
        (i + 1 for i, line in enumerate(lines) if line.strip().upper() == "[DEFAULT]"), 0
    )
    lines[index:index] = additions

    if ctx.obj.get("dry_run"):
        click.echo(f"[dry-run] would add to {path}: {', '.join(additions)}")
        return

    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    click.echo(click.style("✓ ", fg="green") + f"{path}: " + ", ".join(additions))


@rc_group.command("list")
@click.argument("directory", default=".", type=click.Path(exists=True, path_type=Path))
@click.option("--json", "as_json", is_flag=True)
def list_rcs(directory, as_json):
    """Find every rc under a directory and report its version and mode.

    The migration view: which files are still unstamped 0.1, and which describe
    something other than a droplet.
    """
    found = sorted(
        set(Path(directory).rglob("*.operationsdorc"))
        | set(Path(directory).rglob(".operationsdorc"))
    )
    found = [p for p in found if "node_modules" not in p.parts]
    if not found:
        click.echo(f"No .operationsdorc files under {directory}.")
        return

    rows = []
    for path in found:
        try:
            config = load_config(path, "production")
            app = load_app(path) or {}
            rows.append({
                "path": str(path),
                "rc_version": rc_version(config),
                "declared": bool(config.get("RC_VERSION")),
                "deployment": deployment_mode(config),
                "app": app.get("slug") or app.get("name") or "",
                "parent": app.get("parent") or "",
            })
        except (click.UsageError, click.ClickException) as exc:
            rows.append({"path": str(path), "error": str(exc)})

    if as_json:
        click.echo(json.dumps(rows, indent=2))
        return

    click.echo(f"{'RC':52s}  {'VER':5s}  {'DEPLOYMENT':12s}  {'APP':16s}  PARENT")
    for row in rows:
        if "error" in row:
            click.echo(f"{row['path'][-52:]:52s}  " + click.style(f"unreadable: {row['error'][:40]}", fg="red"))
            continue
        version = row["rc_version"] + ("" if row["declared"] else "*")
        click.echo(
            f"{row['path'][-52:]:52s}  {version:5s}  {row['deployment']:12s}  "
            f"{row['app'][:16]:16s}  {row['parent']}"
        )
    if any(not r.get("declared", True) for r in rows if "error" not in r):
        click.echo("\n* version assumed, not declared — `operationsdo rc stamp --rc <path>` to write it in.")


@rc_group.command("keys")
@click.option("--rc", "rc_path", default=None, type=click.Path(path_type=Path))
@click.option("--target", default="production", show_default=True)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def keys(ctx, rc_path, target, as_json):
    """Show the queues and cache keyspace this rc declares.

    A shared Redis is otherwise unattributable: one cluster holds every app's
    keys and nothing on it says which prefix belongs to whom. `redistest` holds
    shopapp's cache, guestapp's, and ads.example's crawl jobs — and the only
    thing that separates them is what each rc writes down here.

        operationsdo rc keys --rc devops/operationsdo/shopapp.operationsdorc
    """
    path = rc_path or Path(ctx.obj.get("_config_path") or ".operationsdorc")
    if not path.exists():
        raise click.ClickException(f"No rc at {path}.")

    config = load_config(path, target)
    sections = load_key_sections(path, config)

    if as_json:
        click.echo(json.dumps(sections, indent=2))
        return

    if not any(sections[n]["declared"] for n in ("queue", "cache")):
        click.echo(f"{path} declares no [queue] or [cache].")
        click.echo("Run the scan-app-keys skill to derive them from the backend.")
        return

    click.echo(f"{path}  (target: {target})")
    for name in ("queue", "cache"):
        block = sections[name]
        if not block["declared"]:
            continue
        kind = block["type"]
        click.echo(f"\n[{name}]  type={kind}  "
                   f"{_redact_uri(block['uri']) if block['uri'] else '(no uri)'}")
        if kind in ABSENT_TYPES:
            # Declared empty on purpose. Say so and move on — there is nothing
            # to tabulate, and "no rows" would read as "not filled in yet".
            click.echo(f"  No {name} at all. Nothing on any Redis belongs to this app "
                       f"through its {name}.")
            continue
        if not block["scannable"]:
            # No keyspace to scan, so there is nothing for scan-app-keys to
            # derive either. Saying "not yet filled in" here would send someone
            # looking for keys that cannot exist.
            click.echo(f"  {kind} is not a Redis keyspace — nothing here lives on a "
                       f"Redis cluster, and the doctor will not SCAN for it.")
            if block["entries"]:
                click.echo(f"  {'ENVIRONMENT':13s} {'ROLE':18s} NAME")
                for entry in block["entries"]:
                    click.echo(f"  {entry['environment'] or 'all':13s} "
                               f"{entry['role']:18s} {entry['pattern']}")
            continue
        if not block["entries"]:
            click.echo("  Type declared, patterns not yet derived. "
                       "Run the scan-app-keys skill to fill them in.")
            continue
        click.echo(f"  {'ENVIRONMENT':13s} {'ROLE':18s} PATTERN")
        for entry in block["entries"]:
            click.echo(f"  {entry['environment'] or 'all':13s} {entry['role']:18s} {entry['pattern']}")

    # Same cluster serving both roles is the normal case, and worth stating:
    # it is why a full cache can stop a queue accepting work.
    both_on_redis = all(
        sections[n]["declared"] and sections[n]["scannable"] for n in ("queue", "cache")
    )
    if (both_on_redis and sections["queue"]["uri"]
            and sections["queue"]["uri"] == sections["cache"]["uri"]):
        click.echo("\nBoth roles are on the SAME cluster — a full cache will refuse "
                   "queue writes too when the policy is noeviction.")


# `rc health basic` — moved to the top-level `operationsdo health rc` (operations.commands.health)
from operations.commands.health import rc_health_legacy_group as health_group  # noqa: E402

rc_group.add_command(health_group)
