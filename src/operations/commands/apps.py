"""DigitalOcean App Platform commands — the ``doctl apps`` replacement.

Why these exist
---------------
Migrating an app from App Platform onto a droplet needs three things App
Platform holds and nothing else does:

1. **the real production environment** — the app spec is the only complete
   record of it (``operationsdo do apps env``);
2. **the list of apps and their default ingress** (``operationsdo do apps list``);
3. **the ability to release a custom domain**, because while an app claims a
   domain DigitalOcean owns that zone's records and refuses to delete them::

       422 unprocessable_entity: Record is managed by an App on this account,
       and cannot be deleted

   Removing the domain from the app spec makes DigitalOcean drop the records
   itself (``operationsdo do apps release-domain``).

The READ commands (``list``, ``get``, ``spec``, ``env``, ``domains``, ``find-domain``) go through
operations.do (``operationsdo.do.apps`` in the SDK): the DigitalOcean token stays there, no doctl.
They need a key with the ``apps`` / ``apps:read`` scope — the list is the whole account, so a key
scoped to one client is refused. One-off: ``operationsdo admin token --reason … -- operationsdo do
apps list``. ``release-domain`` and ``delete`` too (a key with ``apps`` / ``apps:write``).

Typical migration opening move::

    operationsdo do apps list                                   # find the app ids
    operationsdo do apps env <app-id> --format rc >> my.operationsdorc
    operationsdo do apps spec <app-id> -o spec.backup.json      # keep: this is the rollback
    operationsdo do apps release-domain <app-id> --domain example.com
"""

from __future__ import annotations

import json
from pathlib import Path

import click

import os

from operations.ops_api import api_for


class _OpsAppsReader:
    """The read half of the DigitalOcean client, served by operations.do (``do.apps``).

    Same ``get``/``paginate`` shape the commands already use; the app's spec is operations.do's last
    sync of it (``--refresh`` on ``list`` re-syncs first).
    """

    def __init__(self, ctx):
        config = (ctx.obj or {}).get("config") or {}
        # `operationsdo admin token -- …` hands over an account key; it beats an rc key, which is
        # usually scoped to one client and cannot read the account's apps.
        token = (os.environ.get("OPERATIONS_ADMIN_TOKEN") or "").strip() or None
        if not token and not any((config.get(k) or "").strip()
                                 for k in ("OPERATIONS_GITLAB_API_KEY", "OPERATIONS_API_KEY")):
            raise click.ClickException(
                "do apps reads through operations.do and needs a key with the `apps` scope: run it "
                "under `operationsdo admin token --reason \"…\" -- operationsdo do apps …`.")
        self.apps = api_for(config, token=token).sdk.do.apps

    @staticmethod
    def _shape(app: dict) -> dict:
        spec = app.get("app_spec") or app.get("spec") or {}
        return {**app, "spec": spec}

    def refresh(self):
        self.apps.refresh()

    def paginate(self, path, key, params=None):
        return [self._shape(a) for a in (self.apps.list() or {}).get("apps") or []]

    def get(self, path, params=None):
        app_id = path.rstrip("/").rsplit("/", 1)[-1]
        data = self.apps.get(app_id) or {}
        app = data.get("app") or {}
        try:
            app = {**app, "app_spec": self.apps.spec(app_id)}
        except click.ClickException:
            pass
        return {"app": self._shape(app)}

    # The two writes `release-domain` and `delete` need (a key with apps / apps:write).
    def put(self, path, body):
        app_id = path.rstrip("/").rsplit("/", 1)[-1]
        return self.apps.update_spec(app_id, body["spec"])

    def delete(self, path):
        app_id = path.rstrip("/").rsplit("/", 1)[-1]
        return self.apps.delete(app_id)


def reader_from_ctx(ctx) -> _OpsAppsReader:
    return _OpsAppsReader(ctx)


def _yaml_dump(data) -> str:
    """Serialize to YAML when PyYAML is available, else raise a helpful error.

    PyYAML is deliberately not a hard dependency of this package — JSON round-trips
    the spec perfectly and the API accepts it, so YAML is a convenience only.
    """
    try:
        import yaml
    except ImportError:  # pragma: no cover - depends on the environment
        raise click.ClickException(
            "--format yaml needs PyYAML (pip install pyyaml). JSON is the default "
            "and round-trips the spec identically."
        )
    return yaml.safe_dump(data, sort_keys=False)


def _fetch_app(client, app_id: str) -> dict:
    """Return one app's API object (``{id, spec, default_ingress, ...}``).

    The spec lives at ``app.spec``; every command here works from that.
    """
    return client.get(f"/apps/{app_id}").get("app", {})


def _iter_components(spec: dict):
    """Yield ``(component_kind, component_name, component_dict)`` for every component.

    App Platform splits components across several top-level keys, each of which
    can carry its own ``envs``. Missing keys are normal.
    """
    for kind in ("services", "workers", "jobs", "functions", "static_sites"):
        for component in spec.get(kind) or []:
            yield kind, component.get("name", "?"), component


def _collect_envs(spec: dict) -> list[tuple[str, str, str]]:
    """Flatten every env var in a spec into ``(source, key, value)``.

    ``source`` is ``app`` for spec-level vars, else ``<kind>/<component name>``.
    Values DigitalOcean has encrypted (``type: SECRET``) come back as an opaque
    ``EV[1:...]`` blob; they are returned as-is and flagged by the caller, since
    they cannot be decrypted through the API.
    """
    found: list[tuple[str, str, str]] = []
    for env in spec.get("envs") or []:
        found.append(("app", env.get("key", ""), env.get("value", "")))
    for kind, name, component in _iter_components(spec):
        for env in component.get("envs") or []:
            found.append((f"{kind}/{name}", env.get("key", ""), env.get("value", "")))
    return found


@click.group("apps")
@click.pass_context
def apps_group(ctx):
    """Inspect and edit DigitalOcean App Platform apps (replaces `doctl apps`)."""


@apps_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API objects.")
@click.option("--refresh", is_flag=True, help="Ask operations.do to re-sync the account first "
                                              "(runs in the background; list again in a minute).")
@click.pass_context
def list_apps(ctx, as_json, refresh):
    """List every app with its id, name, default ingress and custom domains.

    Replaces ``doctl apps list``. The extra column over doctl is the custom
    domain list, which is what you actually need when working out which app is
    holding a domain you want to move.
    """
    client = reader_from_ctx(ctx)
    if refresh:
        client.refresh()
        click.echo("Re-sync started in operations.do; showing the cached list.", err=True)
    apps = client.paginate("/apps", "apps")
    if as_json:
        click.echo(json.dumps(apps, indent=2))
        return
    if not apps:
        click.echo("No apps on this account.")
        return
    click.echo(f"{'ID':38s}  {'NAME':28s}  {'DOMAINS':34s}  DEFAULT INGRESS")
    for app in apps:
        spec = app.get("spec") or {}
        domains = ",".join(d.get("domain", "") for d in spec.get("domains") or []) or "-"
        click.echo(
            f"{app.get('id', '?'):38s}  {spec.get('name', '?'):28s}  "
            f"{domains:34s}  {app.get('default_ingress', '-')}"
        )


@apps_group.command("get")
@click.argument("app_id")
@click.pass_context
def get_app(ctx, app_id):
    """Show one app's full API object as JSON."""
    click.echo(json.dumps(_fetch_app(reader_from_ctx(ctx), app_id), indent=2))


@apps_group.command("spec")
@click.argument("app_id")
@click.option("--format", "fmt", type=click.Choice(["json", "yaml"]), default="json",
              show_default=True, help="Output format (yaml needs PyYAML).")
@click.option("-o", "--output", type=click.Path(dir_okay=False, writable=True),
              help="Write to a file instead of stdout.")
@click.pass_context
def get_spec(ctx, app_id, fmt, output):
    """Download an app's spec — the ``doctl apps spec get`` replacement.

    Always save this before editing an app. The spec is the only complete record
    of a running App Platform deployment, so the file you write here is your
    rollback.
    """
    spec = _fetch_app(reader_from_ctx(ctx), app_id).get("spec", {})
    text = _yaml_dump(spec) if fmt == "yaml" else json.dumps(spec, indent=2)
    if output:
        Path(output).write_text(text, encoding="utf-8")
        click.echo(f"Wrote {output} ({len(text.splitlines())} lines)")
    else:
        click.echo(text)


@apps_group.command("env")
@click.argument("app_id")
@click.option("--format", "fmt", type=click.Choice(["env", "rc", "table", "json"]),
              default="env", show_default=True,
              help="env: KEY=VALUE  |  rc: .operationsdorc block  |  table: with source  |  json")
@click.option("--component", help="Only vars from this component (e.g. a service name).")
@click.pass_context
def app_env(ctx, app_id, fmt, component):
    """Harvest an app's environment variables.

    This is the first step of any migration off App Platform, and the one worth
    doing carefully: the spec is the only complete record of production config.
    The repo's own ``.env`` files are routinely missing things that only ever
    existed in the spec — SMTP credentials and third-party API keys especially.

    ``--format rc`` emits a block you can paste straight into the
    ``[production]`` section of an ``.operationsdorc``.

    Note on secrets: values DigitalOcean stored as ``type: SECRET`` come back as
    an opaque ``EV[1:...]`` blob and are flagged in the output. They cannot be
    decrypted through the API — recover those from wherever they were originally
    issued.
    """
    spec = _fetch_app(reader_from_ctx(ctx), app_id).get("spec", {})
    envs = _collect_envs(spec)
    if component:
        envs = [e for e in envs if e[0].endswith(f"/{component}") or e[0] == component]
    if not envs:
        click.echo("No environment variables found in this app spec.", err=True)
        return

    if fmt == "json":
        click.echo(json.dumps([{"source": s, "key": k, "value": v} for s, k, v in envs], indent=2))
        return

    if fmt == "table":
        width = max(len(k) for _, k, _ in envs)
        for source, key, value in envs:
            click.echo(f"{source:24s}  {key:{width}s}  {value}")
        return

    # env / rc: de-duplicate by key, keeping the first occurrence, and note any
    # conflicting duplicates rather than silently dropping one.
    seen: dict[str, str] = {}
    conflicts: list[str] = []
    for _, key, value in envs:
        if key in seen and seen[key] != value:
            conflicts.append(key)
        seen.setdefault(key, value)

    if fmt == "rc":
        click.echo(f"# Harvested from App Platform app {app_id} ({spec.get('name', '?')})")
        click.echo("# Paste into the [production] section of your .operationsdorc.")
    for key, value in seen.items():
        if value.startswith("EV[1:"):
            click.echo(f"# {key}=<ENCRYPTED — recover from the issuing service>")
        else:
            click.echo(f"{key}={value}")
    if conflicts:
        click.echo(
            f"# NOTE: components disagree on {', '.join(sorted(set(conflicts)))} — "
            "first value kept; check with `--format table`.",
            err=True,
        )


@apps_group.command("domains")
@click.argument("app_id")
@click.pass_context
def app_domains(ctx, app_id):
    """List the custom domains an app claims."""
    spec = _fetch_app(reader_from_ctx(ctx), app_id).get("spec", {})
    domains = spec.get("domains") or []
    if not domains:
        click.echo("No custom domains (the app is reachable at its default ingress only).")
        return
    for domain in domains:
        click.echo(f"{domain.get('type', '?'):8s}  {domain.get('domain', '?'):34s}  zone={domain.get('zone', '-')}")


@apps_group.command("find-domain")
@click.argument("domain")
@click.pass_context
def find_domain(ctx, domain):
    """Find which app (if any) claims DOMAIN.

    Use when a DNS delete fails with *"Record is managed by an App on this
    account"* and you need to know which app to release it from.
    """
    client = reader_from_ctx(ctx)
    hits = []
    for app in client.paginate("/apps", "apps"):
        spec = app.get("spec") or {}
        for entry in spec.get("domains") or []:
            if entry.get("domain") == domain:
                hits.append((app.get("id"), spec.get("name"), entry.get("type")))
    if not hits:
        click.echo(f"No app claims {domain}.")
        return
    for app_id, name, kind in hits:
        click.echo(f"{app_id}  {name}  ({kind})")
        click.echo(f"  release with: operationsdo do apps release-domain {app_id} --domain {domain}")


@apps_group.command("release-domain")
@click.argument("app_id")
@click.option("--domain", required=True, help="The custom domain to detach.")
@click.option("--backup", type=click.Path(dir_okay=False, writable=True),
              help="Write the pre-change spec here first (strongly recommended).")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def release_domain(ctx, app_id, domain, backup, yes):
    """Detach DOMAIN from an app so DigitalOcean releases its DNS records.

    While an app claims a domain, DigitalOcean manages that zone's records for it
    and refuses to delete them::

        422 unprocessable_entity: Record is managed by an App on this account,
        and cannot be deleted

    Removing the domain from the spec is the supported way out: DigitalOcean
    deletes the matching A/AAAA/CNAME records itself, after which the zone is
    yours and ``operationsdo do dns configure`` can point the name at a droplet.

    The app keeps serving on its default ``*.ondigitalocean.app`` ingress, so it
    remains a usable rollback target. Pass ``--backup`` to save the original
    spec; restoring it re-attaches the domain.
    """
    client = reader_from_ctx(ctx)
    spec = _fetch_app(client, app_id).get("spec", {})
    before = spec.get("domains") or []

    if not any(d.get("domain") == domain for d in before):
        click.echo(f"{domain} is not attached to this app. Nothing to do.")
        click.echo(f"Current: {[d.get('domain') for d in before] or 'no custom domains'}")
        return

    if backup:
        Path(backup).write_text(json.dumps(spec, indent=2), encoding="utf-8")
        click.echo(f"Backed up current spec -> {backup}")

    after = [d for d in before if d.get("domain") != domain]
    click.echo(f"domains: {[d.get('domain') for d in before]} -> {[d.get('domain') for d in after] or '(none)'}")

    if ctx.obj.get("dry_run"):
        click.echo("[dry-run] would PUT the updated spec")
        return
    if not yes:
        click.confirm(
            f"Detach {domain} from app {app_id}? DigitalOcean will delete its DNS records.",
            abort=True,
        )

    spec["domains"] = after
    client.put(f"/apps/{app_id}", {"spec": spec})
    click.echo("Updated. DigitalOcean releases the DNS records asynchronously —")
    click.echo(f"confirm with: operationsdo do dns list-records --domain <zone>")


@apps_group.command("delete")
@click.argument("app_id")
@click.option("--backup", type=click.Path(dir_okay=False, writable=True),
              help="Write the full spec here first (strongly recommended — a "
                   "deleted app cannot be undeleted, only recreated from a spec).")
@click.option("--expect-name", help="Refuse unless the app's name matches exactly. "
                                    "Guards against deleting the wrong id.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def delete_app(ctx, app_id, backup, expect_name, yes):
    """Permanently delete an App Platform app (replaces ``doctl apps delete``).

    The last step of a droplet migration: once the new stack serves every health
    endpoint over real DNS and TLS, the App Platform apps it replaced are just
    cost and confusion. Until then they are the rollback target — do not run this
    before the cutover is verified.

    Deletion is IRREVERSIBLE. There is no undelete; the only way back is to
    recreate the app from its spec, which is why ``--backup`` writes that spec
    out first and why ``--expect-name`` exists to make a mistyped id fail loudly
    rather than quietly delete the wrong thing.

    Refuses while the app still claims a custom domain — releasing it first
    (``operationsdo do apps release-domain``) is what hands the DNS zone back, and deleting
    the app out from under an attached domain leaves records DigitalOcean still
    believes it manages. Pass ``--yes`` only in automation you trust.
    """
    client = reader_from_ctx(ctx)
    app = _fetch_app(client, app_id)
    spec = app.get("spec", {})
    name = spec.get("name", "?")
    domains = [d.get("domain") for d in (spec.get("domains") or [])]

    if expect_name and name != expect_name:
        raise click.ClickException(
            f"App {app_id} is named {name!r}, not {expect_name!r} — refusing to delete."
        )

    click.echo(f"App:     {name}  ({app_id})")
    click.echo(f"Ingress: {app.get('default_ingress') or '-'}")
    click.echo(f"Domains: {domains or '(none)'}")

    if domains:
        raise click.ClickException(
            f"{name} still claims {domains}. Release each one first:\n"
            f"  operationsdo do apps release-domain {app_id} --domain <domain>\n"
            "Otherwise DigitalOcean is left holding DNS records for an app that "
            "no longer exists."
        )

    if backup:
        Path(backup).write_text(json.dumps(spec, indent=2), encoding="utf-8")
        click.echo(f"Backed up spec -> {backup}")

    if ctx.obj.get("dry_run"):
        click.echo("[dry-run] would DELETE this app")
        return

    if not yes:
        if not backup:
            click.echo("WARNING: no --backup given. This spec will not be recoverable.")
        click.confirm(f"Permanently delete app {name} ({app_id})?", abort=True)

    client.delete(f"/apps/{app_id}")
    click.echo(f"Deleted {name} ({app_id}).")



@apps_group.command("restore-spec")
@click.argument("app_id")
@click.option("--file", "spec_file", required=True, type=click.Path(exists=True, dir_okay=False),
              help="A spec saved by `release-domain --backup` / `delete --backup` / `spec -o`.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def restore_spec(ctx, app_id, spec_file, yes):
    """Put a saved spec back on an app — the rollback of `release-domain` (re-attaches its domains).

    Through operations.do (a key with ``apps`` / ``apps:write``). Refuses a spec whose ``name`` is not
    the app's, so a backup of one app cannot be pushed onto another.
    """
    spec = json.loads(Path(spec_file).read_text(encoding="utf-8"))
    if "spec" in spec and isinstance(spec["spec"], dict):
        spec = spec["spec"]
    client = reader_from_ctx(ctx)
    current = _fetch_app(client, app_id).get("spec", {})
    if current.get("name") and spec.get("name") != current.get("name"):
        raise click.ClickException(f"{spec_file} is the spec of {spec.get('name')!r}, but app {app_id} is "
                                   f"{current.get('name')!r} — refusing.")
    now = [d.get("domain") for d in current.get("domains") or []]
    then = [d.get("domain") for d in spec.get("domains") or []]
    click.echo(f"domains: {now or '(none)'} -> {then or '(none)'}")
    if ctx.obj.get("dry_run"):
        click.echo("[dry-run] would PUT the saved spec")
        return
    if not yes:
        click.confirm(f"Restore {spec_file} onto app {app_id}?", abort=True)
    client.put(f"/apps/{app_id}", {"spec": spec})
    click.echo("Restored. DigitalOcean re-creates the domain's records itself (asynchronously).")
