"""``operationsdo gitlab`` — GitLab through operations.do, with no GitLab token in the rc.

operations.do holds the GitLab token (a *connector*, pasted once, encrypted at rest) and binds each
client to a connector plus a project. This group drives that project with nothing but the rc's own
operations.do key:

    operationsdo gitlab status                          # binding + latest pipeline
    operationsdo gitlab health [--json]                 # end-to-end access checklist, exit 1 on a hard failure
    operationsdo gitlab vars list | get K | set K V | rm K | push
    operationsdo gitlab pipelines list | show ID | run [--ref R] [--var K=V] [--wait] | retry | cancel | trace JOB | eta ID | history [ID] [--project P]
    operationsdo gitlab runner now | logs | jobs | stats | job ID [--source gitlab]   (no GitLab polling)
    operationsdo gitlab webhook install | status | remove
    operationsdo gitlab mrs list | create SRC "title" | show IID | close | reopen | merge
    operationsdo gitlab branches list | create NAME | rm NAME

Managing the connectors themselves — and binding a client to one — is account-wide and needs a key
carrying ``gitlab:write`` (``OPERATIONS_GITLAB_API_KEY``, kept in the operations.do repo's own rc only):

    operationsdo gitlab connectors add personal --token-stdin
    operationsdo gitlab connectors project-create personal pamfilico/agora      # find-or-create, private
    operationsdo gitlab bind adsapp --connector personal --project pamfilico/adsapp-suite/adsapp_monorepo

Credentials, in order: ``--token``; for connector/bind commands ``OPERATIONS_GITLAB_API_KEY`` then
``OPERATIONS_API_KEY``; for everything else ``OPERATIONS_API_KEY`` then ``OPERATIONS_GITLAB_API_KEY``.
The client is ``--client``, else the rc's ``OPERATIONS_CLIENT_ID``.
"""

from __future__ import annotations

import functools
import json
import re
import subprocess
import sys
import time
from datetime import date
from pathlib import Path
from urllib.parse import quote

import click
import requests

from operations import gitlab_access
from operations.config import LOCAL_ONLY_KEYS, find_config
from operations.commands.gitlab_runner import runner_group

from operations.ops_api import (  # noqa: E402
    ACCOUNT_KEYS, CLIENT_ID_KEYS, CLIENT_KEYS, DEFAULT_API, Api, api_base as _api_base,
    announce as _announce, api_for, client_ref, seg as _seg,
)

#: Never pushed to GitLab by `vars push`: the whole point of this group is that the GitLab token
#: lives in operations.do, so copying it back into CI variables would undo it.
NEVER_PUSH_PREFIXES = ("GITLAB_TOKEN", "OPERATIONS_GITLAB_API_KEY")

#: Pipeline statuses that are not finished yet — `pipelines wait` keeps polling while in one.
ACTIVE = ("created", "waiting_for_resource", "preparing", "pending", "running")

STATUS_COLOURS = {"success": "green", "failed": "red", "canceled": "yellow", "running": "cyan",
                  "pending": "cyan", "created": "cyan", "manual": "magenta", "skipped": "white"}


# ── plumbing ──────────────────────────────────────────────────────────────────

def _api(ctx, token: str | None, api_url: str | None, *, account: bool) -> Api:
    config = (ctx.obj or {}).get("config") or {}
    return api_for(config, token, api_url, account=account)


def _client(ctx, explicit: str | None) -> str:
    config = (ctx.obj or {}).get("config") or {}
    return client_ref(config, explicit)


def common(account: bool = False, client: bool = True):
    """--token / --api-url / --json (and --client) on every command, resolved into ``api``/``ref``."""

    def decorate(fn):
        @click.option("--token", default=None, help="operations.do API key (overrides the rc).")
        @click.option("--api-url", default=None, help="Override OPERATIONS_API_URL.")
        @click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
        @functools.wraps(fn)
        def wrapper(*args, token, api_url, as_json, **kwargs):
            ctx = click.get_current_context()
            api = _api(ctx, token, api_url, account=account)
            if client:
                api.client_id = _client(ctx, kwargs.pop("client"))
                kwargs["ref"] = f"/gitlab/clients/{_seg(api.client_id)}"
            return fn(*args, api=api, as_json=as_json, **kwargs)

        if client:
            wrapper = click.option("--client", "-C", "client", default=None,
                                   help="Client id or slug (default: rc OPERATIONS_CLIENT_ID).")(wrapper)
        return wrapper

    return decorate


def _dump(data) -> None:
    click.echo(json.dumps(data, indent=2, default=str))


def _status(status: str | None) -> str:
    return click.style((status or "-").ljust(9), fg=STATUS_COLOURS.get(status or "", None))


def _kv(pairs: tuple[str, ...]) -> dict:
    out = {}
    for pair in pairs:
        if "=" not in pair:
            raise click.BadParameter(f"{pair!r} is not KEY=VALUE")
        key, value = pair.split("=", 1)
        out[key.strip()] = value
    return out


# ── the group ─────────────────────────────────────────────────────────────────

@click.group("gitlab")
def gitlab_group():
    """GitLab via operations.do — variables, pipelines, merge requests — no GitLab token in the rc."""


# ── connectors ────────────────────────────────────────────────────────────────

@gitlab_group.group("connectors")
def connectors():
    """GitLab tokens held by operations.do (needs a gitlab:write key)."""


def _connector_line(c: dict) -> str:
    health = click.style("ok", fg="green") if c.get("healthy") else click.style(
        "BROKEN", fg="red")
    clients = ", ".join(x["slug"] for x in c.get("clients") or []) or "-"
    return (f"{c['name'][:20]:20s} {health:>13s}  {(c.get('gitlab_username') or '-')[:16]:16s} "
            f"{(c.get('token_hint') or ''):7s} exp {c.get('token_expires_at') or '-':10s}  "
            f"clients: {clients}")


@connectors.command("list")
@common(account=True, client=False)
def connectors_list(api, as_json):
    """Every connector, its health and the clients bound to it."""
    rows = api.sdk.gitlab.connectors.list()
    if as_json:
        return _dump(rows)
    if not rows:
        click.echo("No GitLab connectors. Add one: operationsdo gitlab connectors add <name> --token-stdin")
    for row in rows:
        click.echo(_connector_line(row))


@connectors.command("add")
@click.argument("name")
@click.option("--gitlab-token", "gitlab_token", default=None,
              help="The GitLab access token. Prefer --token-stdin: argv is visible in `ps`.")
@click.option("--token-stdin", is_flag=True, help="Read the GitLab token from stdin.")
@click.option("--base-url", default=None, help="Self-hosted GitLab root (default gitlab.com).")
@common(account=True, client=False)
def connectors_add(name, gitlab_token, token_stdin, base_url, api, as_json):
    """Store a GitLab token in operations.do. It is verified against GitLab first."""
    if token_stdin:
        gitlab_token = sys.stdin.readline().strip()
    if not gitlab_token:
        gitlab_token = click.prompt("GitLab access token", hide_input=True)
    row = api.sdk.gitlab.connectors.create(name, gitlab_token, base_url=base_url or None)
    if as_json:
        return _dump(row)
    click.echo(f"added connector {row['name']} — GitLab user {row.get('gitlab_username')}, "
               f"scopes {', '.join(row.get('token_scopes') or []) or '?'}, "
               f"expires {row.get('token_expires_at') or 'never'}")


@connectors.command("show")
@click.argument("connector")
@common(account=True, client=False)
def connectors_show(connector, api, as_json):
    row = api.sdk.gitlab.connectors.get(connector)
    if as_json:
        return _dump(row)
    click.echo(_connector_line(row))
    if row.get("last_error"):
        click.echo(click.style(f"  last error: {row['last_error']}", fg="red"))


@connectors.command("rotate")
@click.argument("connector")
@click.option("--token-stdin", is_flag=True, help="Read the new GitLab token from stdin.")
@common(account=True, client=False)
def connectors_rotate(connector, token_stdin, api, as_json):
    """Swap in a new GitLab token. Refused (old one kept) if GitLab does not accept it."""
    new = sys.stdin.readline().strip() if token_stdin else click.prompt(
        "New GitLab access token", hide_input=True)
    row = api.sdk.gitlab.connectors.update(connector, token=new)
    if as_json:
        return _dump(row)
    click.echo(f"rotated {row['name']} → {row.get('token_hint')}")


@connectors.command("rename")
@click.argument("connector")
@click.argument("new_name")
@common(account=True, client=False)
def connectors_rename(connector, new_name, api, as_json):
    row = api.sdk.gitlab.connectors.update(connector, name=new_name)
    _dump(row) if as_json else click.echo(f"renamed to {row['name']}")


@connectors.command("verify")
@click.argument("connector")
@common(account=True, client=False)
def connectors_verify(connector, api, as_json):
    """Ask GitLab again whether the token still works."""
    result = api.sdk.gitlab.connectors.verify(connector)
    if as_json:
        return _dump(result)
    if result["ok"]:
        click.echo(click.style("ok", fg="green") + f" — {result['connector']['gitlab_username']}")
    else:
        raise click.ClickException(result["error"])


@connectors.command("rm")
@click.argument("connector")
@click.option("--yes", is_flag=True, help="Do not ask.")
@common(account=True, client=False)
def connectors_rm(connector, yes, api, as_json):
    """Delete a connector; every client bound to it is unbound."""
    if not yes:
        click.confirm(f"Delete GitLab connector {connector!r}?", abort=True)
    result = api.sdk.gitlab.connectors.delete(connector)
    _dump(result) if as_json else click.echo(
        f"deleted {result['name']}; unbound: {', '.join(result['unbound_clients']) or 'none'}")


@connectors.command("projects")
@click.argument("connector")
@click.option("--search", default=None)
@common(account=True, client=False)
def connectors_projects(connector, search, api, as_json):
    """Projects the connector's token can see — what you can bind a client to."""
    rows = api.sdk.gitlab.connectors.projects(connector, search=search or None) or []
    if as_json:
        return _dump(rows)
    for p in rows:
        click.echo(f"{p['id']:>10}  {p['path_with_namespace']}  ({p.get('default_branch')})")


@connectors.command("project-create")
@click.argument("connector")
@click.argument("project")
@click.option("--name", default=None, help="Display name (default: the path).")
@click.option("--visibility", default="private", show_default=True,
              type=click.Choice(["private", "internal", "public"]))
@click.option("--description", default=None)
@common(account=True, client=False)
def connectors_project_create(connector, project, name, visibility, description, api, as_json):
    """Find-or-create PROJECT (``group[/subgroup]/path``) with the connector's token.

    An existing project is reported and left untouched — safe to re-run. Then bind a client to it:
    ``operationsdo gitlab bind <client> --connector CONNECTOR --project PROJECT``.
    """
    namespace, _, path = project.strip().strip("/").rpartition("/")
    if not namespace or not path:
        raise click.BadParameter("PROJECT must be <group>/<path>, e.g. pamfilico/agora")
    row = api.sdk.gitlab.connectors.create_project(connector, namespace, path, visibility=visibility,
                                                   name=name or None,
                                                   description=description or None) or {}
    if as_json:
        return _dump(row)
    verb = "created" if row.get("created") else "already exists (left untouched)"
    click.echo(f"{row.get('path_with_namespace')}  {verb}")
    click.echo(f"  id          {row.get('id')}")
    click.echo(f"  visibility  {row.get('visibility')}")
    click.echo(f"  ssh         {row.get('ssh_url_to_repo')}")
    click.echo(f"  web         {row.get('web_url')}")


# ── bindings ──────────────────────────────────────────────────────────────────

@gitlab_group.command("bind")
@click.argument("client", required=False)
@click.option("--connector", required=True, help="Connector id or name.")
@click.option("--project", default=None,
              help="Project path or id. Default: the repo the rc sync recorded for the client.")
@click.option("--default-ref", default=None, help="Branch pipelines/MRs default to.")
@common(account=True, client=False)
def bind(client, connector, project, default_ref, api, as_json):
    """Point a client at a connector + project (needs gitlab:write). Sub-apps inherit it."""
    ref = _client(click.get_current_context(), client)
    data = api.sdk.gitlab.bindings.bind(connector, project or None, client=ref,
                                        default_ref=default_ref)
    if as_json:
        return _dump(data)
    click.echo(f"{data['client']['slug']} → {data['connector']['name']} : "
               f"{data['project_path']} (#{data['project_id']})")


@gitlab_group.command("unbind")
@click.argument("client", required=False)
@common(account=True, client=False)
def unbind(client, api, as_json):
    ref = _client(click.get_current_context(), client)
    data = api.sdk.gitlab.bindings.unbind(client=ref)
    if as_json:
        return _dump(data)
    note = f" (now inherits {data['inherited_from']})" if data.get("inherited_from") else ""
    click.echo(f"unbound {data['client']['slug']}{note}")


@gitlab_group.command("clients")
# account=True: a per-client key would list only its own client, which hides the estate.
@common(account=True, client=False)
def clients(api, as_json):
    """Every client and the GitLab binding that applies to it."""
    rows = api.sdk.gitlab.bindings.list()
    if as_json:
        return _dump(rows)
    for r in rows:
        if r["bound"]:
            via = f" (via {r['inherited_from']})" if r.get("inherited_from") else ""
            click.echo(f"{r['client']['slug'][:22]:22s} {r['connector']['name'][:16]:16s} "
                       f"{r['project_path']}{via}")
        else:
            hint = f"  suggested: {r['suggested_project']}" if r.get("suggested_project") else ""
            click.echo(f"{r['client']['slug'][:22]:22s} {'-':16s} unbound{hint}")


def _unbound(binding: dict) -> str | None:
    """Why a binding cannot be used, with the command that fixes it — or None when it can."""
    slug = (binding.get("client") or {}).get("slug") or "<client>"
    bind = (f"operationsdo gitlab bind {slug} --connector <name> --project <group/repo>  "
            "(needs an operations.do key with gitlab:write)")
    if binding.get("bound") is False or not binding.get("connector"):
        hint = (f"\n  suggested project (from the rc sync): {binding['suggested_project']}"
                if binding.get("suggested_project") else "")
        return (f"{slug} is not bound to GitLab (no connector of its own or a parent's) — "
                f"run: {bind}{hint}")
    if not binding.get("project_path") and not binding.get("project_id"):
        return (f"{slug} is bound to connector {binding['connector'].get('name')} but names no "
                f"project — run: {bind}")
    return None


@gitlab_group.command("status")
@common()
def status(ref, api, as_json):
    """The client's binding and its latest pipeline."""
    binding = api.sdk.gitlab.bindings.get(live=True)
    problem = _unbound(binding)
    if problem:
        # Nothing below makes sense without a connector and a project; the pipelines call
        # would only answer 409. Say what is missing and how to fix it.
        if as_json:
            _dump({"binding": binding, "latest_pipeline": None})
        raise click.ClickException(problem)
    try:
        latest = api.sdk.gitlab.pipelines.list(per_page=1) or []
        pipelines_note = None
    except click.ClickException as exc:
        # A project with CI/CD switched off answers 403 on /pipelines. That is a fact
        # about the project, not a broken binding — report it and show the rest.
        latest, pipelines_note = [], exc.message
    if as_json:
        return _dump({"binding": binding, "latest_pipeline": latest[0] if latest else None})
    via = f" (inherited from {binding['inherited_from']})" if binding.get("inherited_from") else ""
    click.echo(f"client   {binding['client']['slug']}{via}")
    click.echo(f"connector {binding['connector']['name']} ({binding['connector']['gitlab_username']})")
    project = binding.get("project") or {}
    click.echo(f"project  {binding['project_path']}  {project.get('web_url', '')}")
    if latest:
        p = latest[0]
        click.echo(f"latest   #{p['id']} {_status(p['status'])} {p['ref']}  {p['web_url']}")
    elif pipelines_note:
        click.echo(f"pipelines unavailable — CI/CD may be disabled on the project ({pipelines_note})")


# ── health ────────────────────────────────────────────────────────────────────

def _mark(check: dict) -> str:
    """✓ passed · ✗ failed (error) · ! failed (warning/info) · - skipped."""
    if check.get("ok") is True:
        return click.style("✓", fg="green")
    if check.get("ok") is None:
        return click.style("-", fg="white", dim=True)
    if check.get("severity") == "error":
        return click.style("✗", fg="red", bold=True)
    return click.style("!", fg="yellow", bold=True)


def print_health(data: dict) -> None:
    binding = data.get("binding") or {}
    where = binding.get("project_path") or "unbound"
    via = (f", inherited from {binding['inherited_from']}" if binding.get("inherited_from")
           else "")
    conn = (binding.get("connector") or {}).get("name")
    extra = f" (connector {conn}{via})" if conn else ""
    click.echo(f"gitlab health  {data['client']['slug']} → {where}{extra}")
    for c in data.get("checks") or []:
        click.echo(f"{_mark(c)} {c['name']:25s} {c.get('detail') or ''}")
        if c.get("fix") and c.get("ok") is False:
            click.echo(click.style(f"    fix: {c['fix']}", fg="cyan"))
    parts = [f"{data.get('passed', 0)} passed", f"{data.get('failed', 0)} failed",
             f"{data.get('warnings', 0)} warnings", f"{data.get('skipped', 0)} skipped"]
    verdict = (click.style("OK", fg="green", bold=True) if data.get("ok")
               else click.style("FAILING", fg="red", bold=True))
    click.echo(f"{verdict}  " + " · ".join(parts))


@gitlab_group.command("health")
@common()
def health(ref, api, as_json):
    """End-to-end check of the client's GitLab access, as a checklist with fixes.

    Binding (own or inherited), connector token (valid, expiry, scopes), project reach and
    access level, CI/CD variables, default-branch protection, runner routing, the
    operationsdo-cli job-token allowlist, and the latest pipeline. Read-only. Exits 1 when a
    hard check fails; warnings (!) and the pipeline status do not fail it.
    """
    data = api.sdk.gitlab.health.check() or {}
    if as_json:
        _dump(data)
    else:
        print_health(data)
    if not data.get("ok"):
        sys.exit(1)


# ── variables ─────────────────────────────────────────────────────────────────

@gitlab_group.group("vars")
def variables():
    """CI/CD variables of the client's project."""


@variables.command("list")
@click.option("--reveal", is_flag=True, help="Include values (needs write access).")
@common()
def vars_list(reveal, ref, api, as_json):
    data = api.sdk.gitlab.variables.list(reveal=reveal, full=True)
    rows = data["variables"]
    if as_json:
        return _dump(rows)
    click.echo(f"{data['binding']['project_path']} — {len(rows)} variable(s)", err=True)
    for v in rows:
        flags = "".join(f for f, on in (("P", v["protected"]), ("M", v["masked"]),
                                         ("H", v.get("hidden")), ("R", v["raw"])) if on)
        value = f"  = {v.get('value')}" if reveal else ""
        click.echo(f"{v['key']:40s} {v['environment_scope']:12s} {flags:4s}{value}")


@variables.command("get")
@click.argument("key")
@click.option("--scope", default="*", show_default=True, help="Environment scope.")
@common()
def vars_get(key, scope, ref, api, as_json):
    v = api.sdk.gitlab.variables.get(key, scope=scope)
    _dump(v) if as_json else click.echo(v.get("value") if v.get("value") is not None else "")


def _flag_body(masked, protected, raw, file_type, scope, description) -> dict:
    body = {}
    for name, value in (("masked", masked), ("protected", protected), ("raw", raw)):
        if value is not None:
            body[name] = value
    if file_type:
        body["variable_type"] = "file"
    if scope:
        body["environment_scope"] = scope
    if description is not None:
        body["description"] = description
    return body


_FLAG_OPTIONS = [
    click.option("--masked/--no-masked", default=None),
    click.option("--protected/--no-protected", default=None),
    click.option("--raw/--no-raw", default=None, help="Do not expand $VARS in the value."),
    click.option("--file", "file_type", is_flag=True, help="A file-type variable."),
    click.option("--scope", default=None, help="Environment scope (default *)."),
    click.option("--description", default=None),
]


def _flags(fn):
    for opt in reversed(_FLAG_OPTIONS):
        fn = opt(fn)
    return fn


@variables.command("set")
@click.argument("key")
@click.argument("value", required=False)
@click.option("--stdin", "from_stdin", is_flag=True, help="Read the value from stdin.")
@_flags
@common()
def vars_set(key, value, from_stdin, masked, protected, raw, file_type, scope, description,
             ref, api, as_json):
    """Create or update KEY."""
    if from_stdin:
        value = sys.stdin.read()
        # A FILE variable is written to disk byte for byte by the runner: an SSH private key without
        # its final newline fails to load ("error in libcrypto"). Only plain values lose the newline.
        if not file_type:
            value = value.rstrip("\n")
    if value is None:
        raise click.UsageError("give VALUE or --stdin")
    result = api.sdk.gitlab.variables.set(
        key, value, **_flag_body(masked, protected, raw, file_type, scope, description))
    _dump(result) if as_json else click.echo(f"{result['action']}: {key} "
                                             f"({result['environment_scope']})")


@variables.command("rm")
@click.argument("key")
@click.option("--scope", default="*", show_default=True)
@common()
def vars_rm(key, scope, ref, api, as_json):
    result = api.sdk.gitlab.variables.delete(key, scope=scope)
    _dump(result) if as_json else click.echo(f"deleted {key} ({scope})")


@variables.command("push")
@click.option("--only", multiple=True, help="Push only these keys (repeatable).")
@click.option("--exclude", multiple=True, help="Skip these keys (repeatable).")
@click.option("--masked/--no-masked", default=False, show_default=True)
@click.option("--protected/--no-protected", default=False, show_default=True)
@click.option("--no-dotenv-keys", is_flag=True,
              help="Do not write the DOTENV_KEYS meta-variable `operationsdo gitlab ci-vars` writes.")
@common()
def vars_push(only, exclude, masked, protected, no_dotenv_keys, ref, api, as_json):
    """Push the rc's merged variables to the project — `operationsdo gitlab ci-vars`, without a GitLab token.

    Honours the global --dry-run. GITLAB_TOKEN* keys are never pushed.
    """
    ctx = click.get_current_context()
    config = (ctx.obj or {}).get("config") or {}
    keys = sorted(k for k in config
                  if not k.startswith(NEVER_PUSH_PREFIXES)
                  and (not only or k in only) and k not in exclude)
    if not keys:
        raise click.ClickException("nothing to push")
    items = [{"key": k, "value": str(config[k]), "masked": masked, "protected": protected}
             for k in keys]
    if not no_dotenv_keys and not only:
        dotenv = " ".join(k for k in keys if k not in LOCAL_ONLY_KEYS)
        items.append({"key": "DOTENV_KEYS", "value": dotenv})
    if (ctx.obj or {}).get("dry_run"):
        for item in items:
            click.echo(f"  [dry-run] {item['key']}")
        click.echo(f"{len(items)} variable(s) would be pushed.")
        return
    result = api.sdk.gitlab.variables.bulk_set(items)
    if as_json:
        return _dump(result)
    click.echo(f"{result['binding']['project_path']}: {result['created']} created, "
               f"{result['updated']} updated")


# ── pipelines ─────────────────────────────────────────────────────────────────

@gitlab_group.group("pipelines")
def pipelines():
    """Pipelines and jobs: list, show, run, wait, retry, cancel, trace."""


def _pipeline_line(p: dict) -> str:
    return (f"#{p['id']:<11} {_status(p['status'])} {p['ref'][:28]:28s} "
            f"{(p.get('created_at') or '')[:19]:19s} {p.get('user') or '':12s} {p['web_url']}")


@pipelines.command("list")
@click.option("--ref", "branch", default=None, help="Only this branch/tag.")
@click.option("--status", "status_filter", default=None)
@click.option("--limit", default=10, show_default=True)
@common()
def pipelines_list(branch, status_filter, limit, ref, api, as_json):
    params = {"per_page": limit}
    if branch:
        params["ref"] = branch
    if status_filter:
        params["status"] = status_filter
    data = api.sdk.gitlab.pipelines.list(full=True, **params)
    if as_json:
        return _dump(data["pipelines"])
    for p in data["pipelines"]:
        click.echo(_pipeline_line(p))


def _show(api, ref, pipeline_id, as_json):
    p = api.sdk.gitlab.pipelines.get(pipeline_id)
    if as_json:
        return _dump(p)
    click.echo(_pipeline_line(p))
    for j in p.get("jobs") or []:
        reason = f"  ({j['failure_reason']})" if j.get("failure_reason") else ""
        click.echo(f"   job {j['id']:<11} {_status(j['status'])} {j['stage'][:14]:14s} "
                   f"{j['name']}{reason}")
    return p


@pipelines.command("show")
@click.argument("pipeline_id", type=int)
@common()
def pipelines_show(pipeline_id, ref, api, as_json):
    """A pipeline and its jobs."""
    _show(api, ref, pipeline_id, as_json)


def _wait(api, ref, pipeline_id, timeout, interval):
    deadline = time.monotonic() + timeout
    last = None
    while True:
        p = api.sdk.gitlab.pipelines.get(pipeline_id)
        if p["status"] != last:
            click.echo(f"  {time.strftime('%H:%M:%S')} {_status(p['status'])}", err=True)
            last = p["status"]
        if p["status"] not in ACTIVE:
            return p
        if time.monotonic() >= deadline:
            raise click.ClickException(
                f"pipeline {pipeline_id} still {p['status']} after {timeout}s — not finished, "
                "not failed. `operationsdo gitlab pipelines show` to check later.")
        time.sleep(interval)


@pipelines.command("run")
@click.option("--ref", "branch", default=None, help="Branch/tag (default: binding/project default).")
@click.option("--var", "variables", multiple=True, help="KEY=VALUE pipeline variable (repeatable).")
@click.option("--wait", "wait_", is_flag=True, help="Block until it finishes; exit 1 unless success.")
@click.option("--timeout", default=1800, show_default=True)
@common()
def pipelines_run(branch, variables, wait_, timeout, ref, api, as_json):
    """Trigger a pipeline."""
    body = {}
    if branch:
        body["ref"] = branch
    if variables:
        body["variables"] = _kv(variables)
    p = api.sdk.gitlab.pipelines.trigger(**body)
    if as_json and not wait_:
        return _dump(p)
    click.echo(f"started #{p['id']} on {p['ref']}  {p['web_url']}")
    if wait_:
        done = _wait(api, ref, p["id"], timeout, 10)
        _show(api, ref, done["id"], as_json)
        if done["status"] != "success":
            sys.exit(1)


@pipelines.command("wait")
@click.argument("pipeline_id", type=int)
@click.option("--timeout", default=1800, show_default=True)
@click.option("--interval", default=10, show_default=True)
@common()
def pipelines_wait(pipeline_id, timeout, interval, ref, api, as_json):
    """Block until a pipeline finishes; exit 1 unless it succeeded."""
    done = _wait(api, ref, pipeline_id, timeout, interval)
    _show(api, ref, pipeline_id, as_json)
    if done["status"] != "success":
        sys.exit(1)


def _span(job: dict) -> str:
    """``10:04:24-10:06:00``, ``10:04:24-…`` while it runs, ``not started`` before."""
    if not job.get("started_at"):
        return f"{'not started':17}"
    return f"{_hms(job.get('started_at'))}-{_hms(job.get('finished_at')) if job.get('finished_at') else '…':8}"


def _hms(stamp: str | None) -> str:
    """``2026-12-09T10:04:24.123Z`` -> ``10:04:24``."""
    return (stamp or "")[11:19] or "--:--:--"


def _secs(value) -> str:
    if value is None:
        return "-"
    n = int(round(float(value)))
    return f"{n // 60}m{n % 60:02d}s" if n >= 60 else f"{n}s"


@pipelines.command("timeline")
@click.argument("pipeline_id", type=int)
@common()
def pipelines_timeline(pipeline_id, ref, api, as_json):
    """Who ran what, when: each job's start-end, how long it waited for a runner, and which runner took it.

    Sorted by start; jobs that never started come last. Read from GitLab's job list, no job log.
    """
    t = api.sdk.gitlab.pipelines.timeline(pipeline_id)
    if as_json:
        return _dump(t)
    p = t.get("pipeline") or {}
    click.echo(f"#{p.get('id')}  {_status(p.get('status'))} {p.get('ref') or '-'}  created {_hms(p.get('created_at'))}")
    click.echo(f"  {'START':8}-{'END':8}  {'WAITED':7} {'RUNNER':24} {'STAGE':12} {'NAME':28} STATUS")
    for j in t.get("jobs") or []:
        runner = (j.get("runner") or {}).get("description") or "-"
        click.echo(f"  {_span(j)}  "
                   f"{_secs(j.get('queued_duration')):7} {runner[:24]:24} {(j.get('stage') or '-')[:12]:12} "
                   f"{(j.get('name') or '-')[:28]:28} {_status(j.get('status'))}")


@pipelines.command("retry")
@click.argument("pipeline_id", type=int)
@common()
def pipelines_retry(pipeline_id, ref, api, as_json):
    p = api.sdk.gitlab.pipelines.retry(pipeline_id)
    _dump(p) if as_json else click.echo(_pipeline_line(p))


@pipelines.command("cancel")
@click.argument("pipeline_id", type=int)
@common()
def pipelines_cancel(pipeline_id, ref, api, as_json):
    p = api.sdk.gitlab.pipelines.cancel(pipeline_id)
    _dump(p) if as_json else click.echo(_pipeline_line(p))


@pipelines.command("trace")
@click.argument("job_id", type=int)
@click.option("--tail", default=200, show_default=True)
@common()
def pipelines_trace(job_id, tail, ref, api, as_json):
    """The last lines of a job's log."""
    t = api.sdk.gitlab.pipelines.trace(job_id, tail=tail)
    if as_json:
        return _dump(t)
    if t["truncated"]:
        click.echo(f"… last {tail} of {t['total_lines']} lines", err=True)
    click.echo(t["trace"])


@pipelines.command("retry-job")
@click.argument("job_id", type=int)
@common()
def pipelines_retry_job(job_id, ref, api, as_json):
    j = api.sdk.gitlab.pipelines.retry_job(job_id)
    _dump(j) if as_json else click.echo(f"job {j['id']} {_status(j['status'])} {j['name']}")


@pipelines.command("cancel-job")
@click.argument("job_id", type=int)
@common()
def pipelines_cancel_job(job_id, ref, api, as_json):
    """Cancel one job (e.g. one stuck pulling its image) — the rest of the pipeline carries on."""
    from operations.commands.gitlab_pages import gl
    j = gl(api, ref, "POST", f"jobs/{job_id}/cancel")
    _dump(j) if as_json else click.echo(f"job {j['id']} {_status(j['status'])} {j['name']}")


@pipelines.command("play")
@click.argument("job_id", type=int)
@common()
def pipelines_play(job_id, ref, api, as_json):
    """Start a manual job (e.g. a gated deploy)."""
    j = api.sdk.gitlab.pipelines.play_job(job_id)
    _dump(j) if as_json else click.echo(f"job {j['id']} {_status(j['status'])} {j['name']}")


# ── merge requests ────────────────────────────────────────────────────────────

@gitlab_group.group("mrs")
def merge_requests():
    """Merge requests: list, show, create, update, close, reopen, merge."""


def _mr_line(m: dict) -> str:
    draft = " [draft]" if m.get("draft") else ""
    return (f"!{m['iid']:<5} {m['state']:7s} {m['source_branch'][:24]:24s} → "
            f"{m['target_branch'][:12]:12s} {m['title'][:60]}{draft}  {m['web_url']}")


@merge_requests.command("list")
@click.option("--state", default="opened", show_default=True,
              type=click.Choice(["opened", "closed", "merged", "locked", "all"]))
@click.option("--limit", default=20, show_default=True)
@common()
def mrs_list(state, limit, ref, api, as_json):
    data = api.sdk.gitlab.merge_requests.list(state=state, per_page=limit, full=True)
    if as_json:
        return _dump(data["merge_requests"])
    for m in data["merge_requests"]:
        click.echo(_mr_line(m))


@merge_requests.command("show")
@click.argument("iid", type=int)
@common()
def mrs_show(iid, ref, api, as_json):
    m = api.sdk.gitlab.merge_requests.get(iid)
    if as_json:
        return _dump(m)
    click.echo(_mr_line(m))
    click.echo(f"  merge status: {m.get('merge_status')}  pipeline: {m.get('pipeline_status')}")


@merge_requests.command("create")
@click.argument("source_branch")
@click.argument("title")
@click.option("--target", "target_branch", default=None, help="Default: binding/project default.")
@click.option("--description", "-d", default=None)
@click.option("--draft", is_flag=True)
@click.option("--remove-source-branch", is_flag=True)
@click.option("--squash", is_flag=True)
@common()
def mrs_create(source_branch, title, target_branch, description, draft, remove_source_branch,
               squash, ref, api, as_json):
    body = {"source_branch": source_branch, "title": title, "draft": draft}
    if target_branch:
        body["target_branch"] = target_branch
    if description:
        body["description"] = description
    if remove_source_branch:
        body["remove_source_branch"] = True
    if squash:
        body["squash"] = True
    m = api.sdk.gitlab.merge_requests.create(**body)
    _dump(m) if as_json else click.echo(_mr_line(m))


@merge_requests.command("update")
@click.argument("iid", type=int)
@click.option("--title", default=None)
@click.option("--description", "-d", default=None)
@click.option("--target", "target_branch", default=None)
@common()
def mrs_update(iid, title, description, target_branch, ref, api, as_json):
    body = {k: v for k, v in (("title", title), ("description", description),
                              ("target_branch", target_branch)) if v is not None}
    m = api.sdk.gitlab.merge_requests.update(iid, **body)
    _dump(m) if as_json else click.echo(_mr_line(m))


@merge_requests.command("close")
@click.argument("iid", type=int)
@common()
def mrs_close(iid, ref, api, as_json):
    m = api.sdk.gitlab.merge_requests.close(iid)
    _dump(m) if as_json else click.echo(_mr_line(m))


@merge_requests.command("reopen")
@click.argument("iid", type=int)
@common()
def mrs_reopen(iid, ref, api, as_json):
    m = api.sdk.gitlab.merge_requests.reopen(iid)
    _dump(m) if as_json else click.echo(_mr_line(m))


@merge_requests.command("merge")
@click.argument("iid", type=int)
@click.option("--squash", is_flag=True)
@click.option("--remove-source-branch", is_flag=True)
@click.option("--when-pipeline-succeeds", is_flag=True)
@click.option("--yes", is_flag=True, help="Do not ask.")
@common()
def mrs_merge(iid, squash, remove_source_branch, when_pipeline_succeeds, yes, ref, api, as_json):
    if not yes:
        click.confirm(f"Merge !{iid}?", abort=True)
    body = {}
    if squash:
        body["squash"] = True
    if remove_source_branch:
        body["should_remove_source_branch"] = True
    if when_pipeline_succeeds:
        body["merge_when_pipeline_succeeds"] = True
    m = api.sdk.gitlab.merge_requests.merge(iid, **body)
    _dump(m) if as_json else click.echo(_mr_line(m))


# ── branches ──────────────────────────────────────────────────────────────────

@gitlab_group.group("branches")
def branches():
    """Branches of the client's project."""


@branches.command("list")
@click.option("--search", default=None)
@common()
def branches_list(search, ref, api, as_json):
    rows = api.sdk.gitlab.branches.list(search=search or None) or []
    if as_json:
        return _dump(rows)
    for b in rows:
        tags = " ".join(t for t, on in (("default", b.get("default")),
                                        ("protected", b.get("protected"))) if on)
        click.echo(f"{b['name'][:48]:48s} {b['commit']['id'] or '':10s} {tags}")


@branches.command("create")
@click.argument("name")
@click.option("--from", "from_ref", default=None, help="Ref to branch from (default: default branch).")
@common()
def branches_create(name, from_ref, ref, api, as_json):
    body = {"branch": name}
    if from_ref:
        body["ref"] = from_ref
    b = api.sdk.gitlab.branches.create(body["branch"], ref=body.get("ref"))
    _dump(b) if as_json else click.echo(f"created {b['name']}")


@branches.command("rm")
@click.argument("name")
@click.option("--yes", is_flag=True)
@common()
def branches_rm(name, yes, ref, api, as_json):
    if not yes:
        click.confirm(f"Delete branch {name!r}?", abort=True)
    result = api.sdk.gitlab.branches.delete(name)
    _dump(result) if as_json else click.echo(f"deleted {name}")


# ── adopt: take GITLAB_TOKEN out of an rc ─────────────────────────────────────

_TOKEN_LINE = re.compile(r"^\s*GITLAB_TOKEN(_[A-Z0-9_]+)?\s*=")


def strip_gitlab_tokens(text: str, note: str) -> tuple[str, list[str]]:
    """Remove every `GITLAB_TOKEN[_SUFFIX]=` line; leave a one-line note where the first was.

    Returns the new text and the KEYS removed (never their values).
    """
    out, removed, noted = [], [], False
    for line in text.splitlines(keepends=True):
        if _TOKEN_LINE.match(line):
            removed.append(line.split("=", 1)[0].strip())
            if not noted:
                out.append(f"; {note}\n")
                noted = True
            continue
        out.append(line)
    return "".join(out), removed


@gitlab_group.command("adopt")
@click.option("--file", "files", multiple=True, type=click.Path(exists=True, dir_okay=False),
              help="Also strip these files (backups, other rcs of the same app). Default: the rc in use.")
@click.option("--yes", is_flag=True, help="Do not ask before rewriting the files.")
@common(client=False)
def adopt(files, yes, api, as_json):
    """Prove this rc reaches GitLab through operations.do, then remove its GITLAB_TOKEN.

    Checks, with the rc's OWN operations.do key and no GitLab token: the client has a
    binding, the GitLab API answers through the proxy, and a minted deploy token can
    read the repository. Only if all three pass are the GITLAB_TOKEN* lines removed.
    """
    ctx = click.get_current_context()
    config = dict((ctx.obj or {}).get("config") or {})
    client = _client(ctx, None)
    ref = f"/gitlab/clients/{_seg(client)}"

    binding = api.sdk.gitlab.bindings.get(client=client)
    if not binding.get("bound"):
        raise click.ClickException(
            f"Client {client!r} has no GitLab connector yet. With a gitlab:write key, run:\n"
            f"    operationsdo gitlab bind {client} --connector <name> --project <path>")
    click.echo(f"✓ bound: {binding['client']['slug']} → {binding['project_path']}"
               + (f" (via {binding['inherited_from']})" if binding.get("inherited_from") else ""))

    resp = requests.get(f"{api.base}{ref}/api/v4/projects/_", headers=api.headers, timeout=60)
    if resp.status_code != 200:
        raise click.ClickException(f"GitLab API through operations.do answered "
                                   f"{resp.status_code}: {resp.text[:200]}")
    click.echo(f"✓ GitLab API via operations.do: {resp.json().get('path_with_namespace')}")

    token_free = {k: v for k, v in config.items() if not k.startswith("GITLAB_TOKEN")}
    repo_url = config.get("GITLAB_REPO_URL") or resp.json().get("http_url_to_repo")
    if repo_url:
        cred = gitlab_access.machine_credential(token_free, "check")
        # A freshly minted deploy token can take a few seconds to be accepted by git
        # (seen on 2 of 21 repos during the fleet migration), so a refusal is retried.
        for attempt in range(4):
            probe = subprocess.run(["git", "ls-remote", "--exit-code",
                                    gitlab_access.git_url(repo_url, cred), "HEAD"],
                                   capture_output=True, text=True, timeout=30)
            if probe.returncode == 0:
                break
            time.sleep(3 * (attempt + 1))
        if probe.returncode != 0:
            raise click.ClickException(f"a deploy token from operations.do could not read "
                                       f"{repo_url}: {probe.stderr.strip()[:200]}")
        click.echo(f"✓ deploy token reads {repo_url}")

    targets = list(files) or [str(find_config(ctx.obj.get("config_path"),
                                              ctx.obj.get("target", "production")))]
    note = (f"GITLAB_TOKEN removed {date.today().isoformat()} by `operationsdo gitlab adopt` — GitLab "
            f"access goes through operations.do (client {client}; `operationsdo gitlab status`)")
    plan = []
    for path in targets:
        text = Path(path).read_text()
        new, removed = strip_gitlab_tokens(text, note)
        if removed:
            plan.append((path, new, removed))
    if not plan:
        click.echo("Nothing to remove — no GITLAB_TOKEN lines in " + ", ".join(targets))
        return
    for path, _, removed in plan:
        click.echo(f"  {path}: remove {', '.join(removed)}")
    if (ctx.obj or {}).get("dry_run"):
        click.echo("[dry-run] nothing written")
        return
    if not yes:
        click.confirm("Rewrite these files?", abort=True)
    for path, new, _ in plan:
        Path(path).write_text(new)
    click.echo(f"done — {sum(len(r) for _, _, r in plan)} line(s) removed from {len(plan)} file(s)")


# ── deploy tokens ─────────────────────────────────────────────────────────────

@gitlab_group.group("deploy-tokens")
def deploy_tokens():
    """Narrow, expiring machine credentials operations.do minted (droplet, build, …)."""


@deploy_tokens.command("list")
@common()
def deploy_tokens_list(ref, api, as_json):
    rows = api.sdk.gitlab.deploy_tokens.list() or []
    if as_json:
        return _dump(rows)
    for t in rows:
        state = "revoked" if t.get("revoked") else ("expired" if t.get("expired") else "active")
        click.echo(f"{t['id']:>9}  {t['name'][:40]:40s} {state:8s} "
                   f"{','.join(t.get('scopes') or []):36s} exp {str(t.get('expires_at'))[:10]}")


@deploy_tokens.command("mint")
@click.argument("purpose", type=click.Choice(sorted(gitlab_access.PURPOSES)))
@common()
def deploy_tokens_mint(purpose, ref, api, as_json):
    """Mint (and rotate) the PURPOSE token. Prints the secret once — for a human handing it to a box."""
    scopes, days = gitlab_access.PURPOSES[purpose]
    data = api.sdk.gitlab.deploy_tokens.mint(purpose, list(scopes), days=days)
    if as_json:
        return _dump(data)
    click.echo(f"{data['name']}: user {data['username']}  expires {str(data['expires_at'])[:10]}"
               f"  (revoked {data['revoked_previous']} previous)")
    click.echo(data["token"])


@deploy_tokens.command("revoke")
@click.argument("token_id", type=int)
@common()
def deploy_tokens_revoke(token_id, ref, api, as_json):
    result = api.sdk.gitlab.deploy_tokens.revoke(token_id)
    _dump(result) if as_json else click.echo(f"revoked {token_id}")


# ── runner (operations.commands.gitlab_runner) ────────────────────────────────

gitlab_group.add_command(runner_group)

# ── watching CI without polling GitLab (operations.commands.gitlab_monitor) ───
from operations.commands.gitlab_monitor import pipelines_eta, pipelines_graph, pipelines_history, webhook_group  # noqa: E402

pipelines.add_command(pipelines_eta)
pipelines.add_command(pipelines_history)
pipelines.add_command(pipelines_graph)
gitlab_group.add_command(webhook_group)

# Imported last: gitlab_pages reuses `common` and `_wait` from this module.
from operations.commands.gitlab_pages import pages_group  # noqa: E402

gitlab_group.add_command(pages_group)
