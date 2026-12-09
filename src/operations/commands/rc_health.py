"""The rc checks behind `operationsdo health rc` — is every rc complete, and does operations.do agree?

For each ``.operationsdorc`` the repo holds (devops/operationsdo/, devops/<app>/operationsdo/, a
root ``.operationsdorc``) it checks two things and prints only what is wrong (``-v`` prints all):

  local      the file itself — gitignored and not tracked, 600, an .example beside it with the same
             sections and keys, [development] / [prod-local] (or the older [staging-local]; INHERIT = production: production data
             on the laptop) / [security], no __FILL_ME__ left, a client id and an API key, RC_VERSION,
             DROPLET_IP for a droplet deploy, [app] client/parent agreeing with the client id
  remote     operations.do, asked with THAT rc's own key — the client exists, its parent is the one
             [app] names, the rc is stored there, it has a GitLab binding (own or inherited) and the
             job/pipeline webhook is installed

✗ fails (exit 1), ⚠ warns (exit 1 with --strict). Values are never printed — key names only.
The command, the report format and the other subjects live in ``operations.commands.health``.
"""

from __future__ import annotations

import configparser
import json
import re
import os
import stat
import subprocess
from pathlib import Path

import click
import requests

from operations.commands.run import find_rcs
from operations.config import deployment_mode, load_config

FAIL, WARN, OK, SKIP = "fail", "warn", "ok", "skip"
MARK = {FAIL: click.style("✗", fg="red"), WARN: click.style("⚠", fg="yellow"), OK: click.style("✓", fg="green"),
        SKIP: click.style("–", dim=True)}
CLIENT_KEYS = ("OPERATIONS_CLIENT_ID", "OPERATIONS_CLIENT")
DEFAULT_API = "https://api.operations.do"


#: The production-data-on-.local run section, preferred name first.
PROD_LOCAL_SECTIONS = ("prod-local", "staging-local")


def _parser(path: Path) -> configparser.ConfigParser:
    p = configparser.ConfigParser(interpolation=None, strict=False)
    p.optionxform = str.upper  # keys compare upper-case, as load_config sees them
    p.read_string(path.read_text())
    return p


def _val(p: configparser.ConfigParser, key: str, section: str | None = None) -> str:
    sec = p[section] if section and section in p else p[p.default_section]
    return (sec.get(key) or "").strip().strip('"').strip("'")


def _own_keys(p: configparser.ConfigParser) -> set[tuple[str, str]]:
    """(section, key) for every key a section sets itself; [DEFAULT]'s keys once, as DEFAULT."""
    keys = {("DEFAULT", k) for k in p.defaults()}
    for sec in p.sections():
        keys |= {(sec, k) for k in p[sec] if k not in p.defaults()}
    return keys


def _git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)


def _uuid_like(v: str) -> bool:
    return len(v) == 36 and v.count("-") == 4


def check_local(rc: Path, root: Path) -> tuple[list[tuple[str, str, str]], dict]:
    out: list[tuple[str, str, str]] = []
    add = lambda level, name, detail="": out.append((level, name, detail))  # noqa: E731
    try:
        p = _parser(rc)
    except configparser.Error as exc:
        add(FAIL, "parses", str(exc).splitlines()[0][:120])
        return out, {}
    sections = set(p.sections())

    # secrets stay out of git
    rel = os.path.relpath(rc, root)
    if _git(["rev-parse", "--is-inside-work-tree"], root).returncode == 0:
        if _git(["ls-files", "--error-unmatch", rel], root).returncode == 0:
            add(FAIL, "not tracked by git", f"{rel} is COMMITTED — it holds secrets; git rm --cached it and rotate them")
        elif _git(["check-ignore", "-q", rel], root).returncode != 0:
            add(FAIL, "gitignored", f"{rel} is not ignored — one `git add .` from being committed")
        else:
            add(OK, "gitignored")
    mode = stat.S_IMODE(rc.stat().st_mode)
    add(OK if not mode & 0o077 else WARN, "permissions 600", "" if not mode & 0o077 else f"is {oct(mode)} — chmod 600")

    # the tracked example mirrors it
    example = rc.with_name(rc.name + ".example")
    if not example.exists():
        add(WARN, ".example beside it", f"no {example.name}: a fresh clone cannot see what this rc needs")
    else:
        try:
            ex = _parser(example)
            only_real = sorted(sections - set(ex.sections()))
            only_ex = sorted(set(ex.sections()) - sections)
            missing_keys = sorted(f"[{sec}] {k}" if sec != "DEFAULT" else k
                                  for sec, k in _own_keys(p) - _own_keys(ex))
            if only_real or only_ex or missing_keys:
                bits = []
                if only_real:
                    bits.append("sections only in the rc: " + ", ".join(only_real))
                if only_ex:
                    bits.append("sections only in the example: " + ", ".join(only_ex))
                if missing_keys:
                    bits.append(f"{len(missing_keys)} key(s) not in the example: " + ", ".join(missing_keys[:8])
                                + ("…" if len(missing_keys) > 8 else ""))
                add(WARN, ".example in step", "; ".join(bits))
            else:
                add(OK, ".example in step")
        except configparser.Error as exc:
            add(WARN, ".example parses", str(exc).splitlines()[0][:120])

    # sections that make the rc usable everywhere
    try:  # the CLI's own reading of the mode (an rc with no DEPLOYMENT is a droplet)
        deployment = deployment_mode(load_config(rc, "production")) if "production" in sections else "none"
    except (click.ClickException, click.UsageError, configparser.Error, KeyError, ValueError):
        deployment = _val(p, "DEPLOYMENT", "production") or _val(p, "DEPLOYMENT") or "droplet"
    deploys = "production" in sections and deployment not in ("none", "inventory")
    if "production" not in sections and "app" not in sections:
        add(WARN, "[production]", "no [production] (and no [app]) — what does this rc describe?")
    local_run = next((s for s in ("development", "local") if s in sections), None)
    if local_run is None:
        add(WARN, "[local]", "no [local] (or [development]): `operationsdo run` has nothing to run locally "
                             "(ops-retire-upbuild)")
    else:
        add(OK, f"[{local_run}]")
    if deploys:
        # [prod-local] is the name in the per-app layout spec (codespec docs/deploy/app-layout.md);
        # [staging-local] is the older name and still counts.
        local_prod = next((s for s in PROD_LOCAL_SECTIONS if s in sections), None)
        if local_prod is None:
            add(WARN, "[prod-local]", "no [prod-local] (or [staging-local]): no way to run this stack locally on "
                                      "production data (INHERIT = production, ops-run-sections)")
        elif _val(p, "INHERIT", local_prod).lower() != "production":
            add(WARN, f"[{local_prod}] INHERIT", f"[{local_prod}] does not set INHERIT = production")
        else:
            add(OK, f"[{local_prod}]")
        if "security" not in sections:
            add(WARN, "[security]", "no [security]: `operationsdo harden` / `operationsdo verify security` have nothing to apply")
    fill = sorted({f"[{s}] {k}" if s != p.default_section else k
                   for s in [p.default_section, *sections] for k, v in (p[s].items() if s in p else [])
                   if "__FILL_ME" in (v or "") and (s == p.default_section or k not in p.defaults())})
    if fill:
        add(FAIL if deploys else WARN, "no __FILL_ME__ left", ", ".join(fill[:8]) + ("…" if len(fill) > 8 else ""))
    if not _val(p, "RC_VERSION"):
        add(WARN, "RC_VERSION", "not declared — `operationsdo rc stamp --rc <path>`")
    if deployment == "droplet" and not (_val(p, "DROPLET_IP", "production") or _val(p, "DROPLET_IP")):
        add(FAIL, "DROPLET_IP", "DEPLOYMENT = droplet but no DROPLET_IP")

    # who this rc is in operations.do
    client_id = next((v for v in (_val(p, k) for k in CLIENT_KEYS) if v), "")
    app_client = _val(p, "CLIENT", "app")
    app_parent = _val(p, "PARENT", "app")
    key = _val(p, "OPERATIONS_API_KEY")
    if not client_id and not app_client:
        add(FAIL, "client named", "neither OPERATIONS_CLIENT_ID in [DEFAULT] nor `client =` in [app]")
    elif not client_id:
        add(WARN, "OPERATIONS_CLIENT_ID", f"[app] says client = {app_client}, but [DEFAULT] has no OPERATIONS_CLIENT_ID "
                                          "(operationsdo gitlab / client commands cannot tell which client this is)")
    elif app_client and not _uuid_like(client_id) and client_id != app_client:
        add(FAIL, "client agrees", f"OPERATIONS_CLIENT_ID = {client_id} but [app] client = {app_client}")
    else:
        add(OK, "client named")
    if not key:
        add(WARN, "OPERATIONS_API_KEY", "no key: nothing can be checked on operations.do, CI cannot reach it")
    ident = {"client_id": client_id, "app_client": app_client, "app_parent": app_parent, "key": key,
             "api": (_val(p, "OPERATIONS_API_URL") or DEFAULT_API).rstrip("/").removesuffix("/api/v1"),
             "gitlab_client": _val(p, "OPERATIONS_GITLAB_CLIENT")}
    return out, ident


def _get(api: str, key: str, path: str):
    headers = {"X-API-Key": key} if key.startswith("ops_") else {"SAAS-TOKEN": key}
    try:
        r = requests.get(f"{api}/api/v1{path}", headers=headers, timeout=60)
    except requests.RequestException as exc:
        return None, f"unreachable: {exc.__class__.__name__}"
    try:
        body = r.json()
    except ValueError:
        return None, f"{r.status_code} non-JSON"
    if r.status_code >= 400 or body.get("error"):
        return None, f"{r.status_code} {body.get('ui_message') or body.get('message') or ''}".strip()
    return body.get("data", body), None


def find_client(ident: dict, api_override: str | None) -> tuple[dict | None, str | None]:
    """The operations.do client this rc names, as its own key sees it → (client, error).
    Sets ident["slug"] / ident["parent_slug"] when found (the report is filed under the slug)."""
    api = (api_override or ident["api"]).rstrip("/").removesuffix("/api/v1")
    want = ident.get("client_id") or ident.get("app_client")
    clients, err = _get(api, ident["key"], "/user/clients")
    if err:
        return None, err
    clients = clients if isinstance(clients, list) else (clients or {}).get("clients") or []
    client = next((c for c in clients if want in (c.get("id"), c.get("slug"))), None)
    if client is None and ident.get("app_client"):
        client = next((c for c in clients if c.get("slug") == ident["app_client"]), None)
    if client is not None:
        ident["slug"] = client.get("slug")
        ident["parent_slug"] = client.get("parent_slug") or None
    return client, None


def check_remote(ident: dict, api_override: str | None) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    add = lambda level, name, detail="": out.append((level, name, detail))  # noqa: E731
    if not ident.get("key"):
        return out
    api = (api_override or ident["api"]).rstrip("/").removesuffix("/api/v1")
    want = ident.get("client_id") or ident.get("app_client")
    client, err = find_client(ident, api_override)
    if err:
        # unreachable is not the rc's fault; a refused key is
        add(WARN if err.startswith(("unreachable", "5")) else FAIL, "operations.do answers", f"{api}: {err}")
        return out
    if client is None:
        add(FAIL, "client exists", f"no client {want!r} visible to this rc's key on {api} — create it "
                                   "(ops-register-suite) or scope the key to it")
        return out
    slug = client.get("slug")
    add(OK, "client exists", slug)
    parent = client.get("parent_slug") or ""
    if ident.get("app_parent") and parent != ident["app_parent"]:
        add(FAIL, "parent agrees", f"[app] parent = {ident['app_parent']} but operations.do has "
                                   f"{parent or 'no parent'} — `operationsdo client set-parent {slug} {ident['app_parent']}`")
    elif parent and not ident.get("app_parent"):
        add(WARN, "parent declared", f"operations.do puts {slug} under {parent}; [app] has no `parent = {parent}`")
    elif ident.get("app_parent"):
        add(OK, "parent agrees", parent)
    if client.get("rc_stored") is False:
        add(WARN, "rc stored", f"operations.do holds no copy — `operationsdo client push {slug} --rc <rc>`")
    binding, err = _get(api, ident["key"], f"/gitlab/clients/{slug}")
    if err or not binding:
        add(WARN, "GitLab binding", f"none for {slug} or a parent ({err or 'unbound'}) — "
                                    "`operationsdo gitlab bind <suite> --connector … --project …`")
        return out
    path = binding.get("project_path") or (binding.get("binding") or {}).get("project_path")
    inherited = binding.get("inherited_from") or (binding.get("binding") or {}).get("inherited_from")
    if not path and not binding.get("bound", True):
        add(WARN, "GitLab binding", f"{slug} is not bound and inherits no binding")
        return out
    add(OK, "GitLab binding", f"{path or '?'}" + (f" (from {inherited})" if inherited else ""))
    hook, err = _get(api, ident["key"], f"/gitlab/clients/{slug}/webhook")
    if err:
        add(WARN, "GitLab webhook", f"could not ask: {err}")
    elif not (hook or {}).get("installed"):
        add(WARN, "GitLab webhook", f"not installed on {path} — `operationsdo gitlab webhook install -C {slug}` "
                                    "(pipelines then reach operations.do without polling GitLab)")
    else:
        add(OK, "GitLab webhook", f"{hook.get('events') or 0} event(s)")
    return out
