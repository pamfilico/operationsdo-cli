"""``operationsdo do appspec`` — read and modify a DigitalOcean App Platform spec.

Separate from ``operationsdo do apps`` on purpose. ``apps`` answers questions — what exists,
which domains, what env is set. This group CHANGES a running application, and
every command in it triggers a deployment. Keeping the two apart means nobody
reaches a mutating command while browsing.

    operationsdo do appspec <app-id>              append-env --key KEY=VALUE
    operationsdo do appspec <app-id>/<component>  append-env --key KEY=VALUE
    operationsdo do appspec <app-id>              restore <backup.json>

The TARGET comes before the verb on purpose. An App Platform app is a tree —
app-level env, then per-service, per-worker and per-job env that overrides it —
so nearly everything you will ever want to do here needs a target first and a
verb second. Putting the id in the group means the next command (scale a
component, change an image tag, set an instance count) slots in beside these
two without inventing a second way to say which thing it acts on.

``<app-id>/<component>`` addresses one component; a bare id addresses the app.

There is no per-variable endpoint in the App Platform API: the whole spec is
read, edited in memory and PUT back. Everything not being changed has to
survive that round trip, which is why these commands back the spec up first and
refuse to overwrite a key unless told to.
"""

from __future__ import annotations

import json
from pathlib import Path

import click

from operations.do_client import client_from_ctx
from operations.commands.apps import _collect_envs, _fetch_app, _iter_components


@click.group("appspec")
@click.argument("target")
@click.pass_context
def appspec_group(ctx, target):
    """Modify an App Platform spec. Every command here redeploys the app.

    TARGET is an app id, or ``<app-id>/<component-name>`` to act on one
    component's env rather than the app-level env.
    """
    app_id, _, component = target.partition("/")
    ctx.ensure_object(dict)
    ctx.obj["appspec_app_id"] = app_id
    ctx.obj["appspec_component"] = component or None


#: Env types App Platform accepts. SECRET is encrypted at rest by DigitalOcean
#: and comes back as an opaque ``EV[1:...]`` blob that cannot be read again
#: through the API — which is why setting one is a one-way door worth naming.
ENV_TYPES = ("GENERAL", "SECRET")

#: Where a var can live. App-level applies to every component; a component
#: scope applies to exactly one and overrides the app-level value.
def _resolve_scope(spec: dict, scope: str | None):
    """Return the dict whose ``envs`` list should be edited, and a label for it."""
    if not scope or scope == "app":
        return spec, "app"
    for kind, name, component in _iter_components(spec):
        if name == scope or f"{kind}/{name}" == scope:
            return component, f"{kind}/{name}"
    known = ", ".join(name for _k, name, _c in _iter_components(spec)) or "none"
    raise click.ClickException(
        f"No component named {scope!r}. Components on this app: {known}. "
        "Use --scope app for an app-level variable."
    )


@appspec_group.command("append-env")
@click.option("--key", "keys", multiple=True, required=True,
              help="KEY=VALUE to set. Repeatable.")
@click.option("--type", "env_type", type=click.Choice(ENV_TYPES, case_sensitive=False),
              default="GENERAL", show_default=True,
              help="SECRET is encrypted by DigitalOcean and unreadable afterwards.")
@click.option("--backup", "backup", type=click.Path(dir_okay=False, writable=True),
              default=None, help="Where to write the CURRENT spec first. "
                                 "Defaults to ./<app>-spec-<timestamp>.json.")
@click.option("--overwrite", is_flag=True,
              help="Replace a key that already exists. Without it, existing keys are refused.")
@click.option("--dry-run", is_flag=True, help="Show the change, send nothing.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def append_env(ctx, keys, env_type, backup, overwrite, dry_run, yes):
    """Add or update environment variables on a live App Platform app.

    \b
      operationsdo do apps append-env <app-id> --key SQLALCHEMY_DATABASE_URI_RENTAPP=postgresql://...

    **Updating a spec triggers a deployment.** DigitalOcean has no way to change
    an env var without rolling the app, so this is a production event, not a
    config edit. That is why the current spec is written to a file BEFORE
    anything is sent: if the new value is wrong, the fix is
    ``operationsdo do appspec <app-id> restore <backup>`` rather than reconstructing 43 env
    vars by hand.

    The whole spec is read, modified in memory and PUT back. That is the only
    shape the API offers — there is no per-variable endpoint — which is exactly
    why every other key must survive the round trip untouched, and why this
    refuses to overwrite an existing key unless told to.
    """
    app_id = ctx.obj["appspec_app_id"]
    scope = ctx.obj["appspec_component"] or "app"
    client = client_from_ctx(ctx)

    parsed: list[tuple[str, str]] = []
    for raw in keys:
        if "=" not in raw:
            raise click.ClickException(
                f"--key expects KEY=VALUE, got {raw!r}."
            )
        name, _, value = raw.partition("=")
        name = name.strip()
        if not name:
            raise click.ClickException(f"Empty key name in {raw!r}.")
        parsed.append((name, value))

    app = _fetch_app(client, app_id)
    spec = app.get("spec") or {}
    if not spec:
        raise click.ClickException(f"App {app_id} returned no spec.")

    target, label = _resolve_scope(spec, scope)
    envs = list(target.get("envs") or [])
    existing = {env.get("key"): env for env in envs}

    # Refuse before writing a backup: nothing has changed yet, so nothing to undo.
    clashes = [name for name, _v in parsed if name in existing]
    if clashes and not overwrite:
        raise click.ClickException(
            f"Already set on {label}: {', '.join(clashes)}. Pass --overwrite to "
            "replace, after checking what the current value is — a wrong "
            "database URI here is a production outage."
        )

    from datetime import datetime, timezone
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H-%M-%S")
    backup_path = Path(backup or f"{spec.get('name', app_id)}-spec-{stamp}.json")

    click.echo(f"app        {spec.get('name')} ({app_id})")
    click.echo(f"scope      {label}")
    click.echo(f"type       {env_type.upper()}")
    for name, value in parsed:
        was = existing.get(name, {}).get("value")
        shown = "<hidden>" if env_type.upper() == "SECRET" else value
        if was is None:
            click.echo(f"  + {name} = {shown}")
        else:
            old = "<encrypted>" if str(was).startswith("EV[") else was
            click.echo(f"  ~ {name} = {shown}   (was {old})")
    click.echo(f"\n{len(_collect_envs(spec))} env var(s) on this app will be preserved.")
    click.echo("Updating the spec TRIGGERS A DEPLOYMENT of this app.")

    if dry_run:
        click.echo("\n[dry-run] nothing sent.")
        return

    backup_path.write_text(json.dumps(app, indent=2), encoding="utf-8")
    click.echo(f"\nCurrent spec saved to {backup_path}")

    if not yes:
        click.confirm("Apply and redeploy?", abort=True)

    for name, value in parsed:
        entry = existing.get(name)
        if entry is not None:
            entry["value"] = value
            entry["type"] = env_type.upper()
            entry.pop("encrypted_value", None)
        else:
            envs.append({"key": name, "value": value, "scope": "RUN_AND_BUILD_TIME",
                         "type": env_type.upper()})
    target["envs"] = envs

    client.put(f"/apps/{app_id}", {"spec": spec})
    click.echo(f"✓ updated {label}; a deployment has been triggered.")
    click.echo(f"  rollback: operationsdo do appspec {app_id} restore {backup_path}")


@appspec_group.command("restore")
@click.argument("spec_file", type=click.Path(exists=True, dir_okay=False))
@click.option("--yes", is_flag=True)
@click.pass_context
def restore(ctx, spec_file, yes):
    """Replace an app's spec from a file — the rollback for ``append-env``.

    Accepts either a raw spec or the ``{app: {...}}`` object that
    ``append-env`` backs up, because the thing you have in your hand during a
    rollback is whatever was written, and guessing wrong costs another deploy.
    """
    app_id = ctx.obj["appspec_app_id"]
    payload = json.loads(Path(spec_file).read_text(encoding="utf-8"))
    spec = payload.get("spec") or payload.get("app", {}).get("spec") or payload
    if "name" not in spec:
        raise click.ClickException(
            f"{spec_file} does not look like an app spec (no 'name')."
        )
    click.echo(f"Restore spec '{spec.get('name')}' onto {app_id}.")
    click.echo(f"{len(_collect_envs(spec))} env var(s) in this file.")
    click.echo("This TRIGGERS A DEPLOYMENT.")
    if not yes:
        click.confirm("Apply?", abort=True)
    client = client_from_ctx(ctx)
    client.put(f"/apps/{app_id}", {"spec": spec})
    click.echo("✓ spec restored; a deployment has been triggered.")


#: Phases a deployment stops at. Everything else means it is still moving.
TERMINAL_PHASES = ("ACTIVE", "ERROR", "CANCELED", "SUPERSEDED")

#: Phase -> whether it is a success. SUPERSEDED is neither: it means another
#: deployment replaced this one mid-flight, which is usually someone else
#: pushing rather than a failure, and reporting it as an error sends people
#: hunting for a build problem that does not exist.
PHASE_OK = {"ACTIVE": True, "ERROR": False, "CANCELED": False, "SUPERSEDED": None}


def _fetch_deployment(client, app_id: str, deployment_id: str | None) -> dict:
    if deployment_id:
        return client.get(f"/apps/{app_id}/deployments/{deployment_id}").get(
            "deployment", {}
        )
    listed = client.get(
        f"/apps/{app_id}/deployments", params={"per_page": 1}
    ).get("deployments") or []
    if not listed:
        raise click.ClickException(f"App {app_id} has no deployments.")
    return listed[0]


def _flatten_steps(progress: dict, component: str | None) -> list[tuple[str, str, str]]:
    """``(path, status, component)`` for every step, parents included.

    Flattened because the nesting is only two deep and a flat list is what you
    can diff between polls — which is what makes it possible to print a line
    when something CHANGES rather than redrawing the whole tree every second.
    """
    rows: list[tuple[str, str, str]] = []
    for step in progress.get("steps") or []:
        name = step.get("name", "?")
        rows.append((name, str(step.get("status")), ""))
        for sub in step.get("steps") or []:
            sub_component = sub.get("component_name") or ""
            if component and sub_component and sub_component != component:
                continue
            rows.append((f"{name}/{sub.get('name', '?')}",
                         str(sub.get("status")), sub_component))
    return rows


@appspec_group.command("monitor")
@click.option("--deployment", "deployment_id", default=None,
              help="Deployment id. Defaults to the most recent one.")
@click.option("--interval", default=10, show_default=True,
              help="Seconds between polls.")
@click.option("--timeout", default=1800, show_default=True,
              help="Give up after this many seconds. The deployment continues.")
@click.option("--logs", is_flag=True,
              help="On failure, print the tail of the failing component's build log.")
@click.pass_context
def monitor(ctx, deployment_id, interval, timeout, logs):
    """Watch a deployment until it finishes.

    \b
      operationsdo do appspec <app-id> monitor
      operationsdo do appspec <app-id>/<component> monitor --logs

    Prints a line when a step CHANGES rather than redrawing every poll, so the
    output is a readable history of what happened instead of a spinner. With a
    component target, only that component's steps are shown — useful on an app
    where one service is slow and four are not.

    Exit status is the point: 0 when the deployment goes ACTIVE, 1 when it
    fails. That makes this usable as a gate in CI, where the failure mode to
    avoid is a deploy step that returns success the moment the API accepts the
    request and says nothing about whether the app actually came up.

    Timing out does NOT cancel anything — the deployment carries on, this just
    stops watching.
    """
    import time

    app_id = ctx.obj["appspec_app_id"]
    component = ctx.obj["appspec_component"]
    client = client_from_ctx(ctx)

    deployment = _fetch_deployment(client, app_id, deployment_id)
    deployment_id = deployment.get("id")
    click.echo(f"deployment {str(deployment_id)[:8]}  "
               f"cause: {deployment.get('cause') or '-'}")
    if component:
        click.echo(f"component  {component}")

    seen: dict[str, str] = {}
    phase = None
    started = time.monotonic()

    while True:
        deployment = _fetch_deployment(client, app_id, deployment_id)
        new_phase = deployment.get("phase")
        if new_phase != phase:
            phase = new_phase
            click.echo(f"  phase -> {phase}")

        progress = deployment.get("progress") or {}
        for path, status, comp in _flatten_steps(progress, component):
            if seen.get(path) != status:
                seen[path] = status
                suffix = f"  ({comp})" if comp else ""
                click.echo(f"    {path:32} {status}{suffix}")

        if phase in TERMINAL_PHASES:
            break
        if time.monotonic() - started > timeout:
            click.echo(f"\nStopped watching after {timeout}s — the deployment is "
                       f"still {phase}. It has NOT been cancelled.")
            raise SystemExit(1)
        time.sleep(interval)

    done = progress.get("success_steps") or 0
    total = progress.get("total_steps") or 0
    click.echo(f"\n{phase}  ({done}/{total} steps)")

    ok = PHASE_OK.get(phase)
    if ok is None:
        click.echo("Superseded by a newer deployment — not a failure.")
        return
    if ok:
        return

    if logs:
        # Only on failure, and only the tail: a full build log is thousands of
        # lines and the reason is almost always in the last few.
        for log_type in ("BUILD", "DEPLOY"):
            try:
                body = client.get(
                    f"/apps/{app_id}/deployments/{deployment_id}/logs",
                    params={"type": log_type, "follow": "false"},
                )
            except Exception as exc:  # noqa: BLE001
                click.echo(f"  ({log_type} logs unavailable: {exc})")
                continue
            for entry in (body.get("historic_urls") or [])[:2]:
                click.echo(f"  {log_type} log: {entry}")
    raise SystemExit(1)
