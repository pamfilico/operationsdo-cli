"""`operationsdo health <subject>` — is this repo's setup sound, one subject at a time.

    operationsdo health rc         every rc complete (gitignored, 600, .example in step, sections,
                                   client named) and operations.do agrees (client, parent, GitLab)
    operationsdo health droplet    every rc that deploys to a droplet: the droplet is there and well
                                   (ssh, containers, disk, DNS → its IP, https); an rc that deploys
                                   somewhere else says so — "no droplet (app-platform)"
    operationsdo health            every subject, one report each

The subject is the subcommand (each has its own options); how deep to look is ``--level``
(only ``basic`` exists today). More subjects (dns, gitlab) join as subcommands.

Every run is kept twice:
  repo         devops/operationsdo/health/<subject>/<UTC time>.json  (structured, versioned)
               + .md beside it (the same, readable)
  operations.do  one revision per client, sent with that client's own rc key; the client page
               lists them per subject.

Format (``schema_version`` 2): {schema: operationsdo.health, schema_version: 2, kind: <subject>,
level, generated_at, cli_version, repo{name,remote,head,branch}, summary{fails,warnings,skipped,
checks,rcs}, rcs: [{rc, client, parent, checks: [{id: <subject>.<scope>.<name>, level:
ok|warn|fail|skip, check, detail}]}]}. Version 1 was `operationsdo rc health basic`'s
(operationsdo.rc-health, kind "basic"); operations.do still reads it.

✗ fails (exit 1), ⚠ warns (exit 1 with --strict), – does not apply. Values are never printed.
"""

from __future__ import annotations

import ipaddress
import json
import os
import re
import socket
from datetime import datetime, timezone
from pathlib import Path

import click
import paramiko
import requests

from operations.commands.rc_health import (
    FAIL, MARK, OK, SKIP, WARN, _git, check_local, check_remote, find_client,
)
from operations.commands.run import find_rcs
from operations.config import deployment_mode, load_config
from operations.ssh import changed_host_key_message, load_private_key, trust_on_first_use

SCHEMA = "operationsdo.health"
SCHEMA_VERSION = 2
LEVELS = ("basic",)
ORDER = {FAIL: 0, WARN: 1, SKIP: 2, OK: 3}


# ── subjects ────────────────────────────────────────────────────────────────────────────────

def _rc_subject(rc: Path, root: Path, ident: dict, local: list, opts: dict) -> list[dict]:
    remote = [] if opts["offline"] or not ident else check_remote(ident, opts["api_url"])
    return [_check("rc", "local", *c) for c in local] + [_check("rc", "remote", *c) for c in remote]


def _droplet_subject(rc: Path, root: Path, ident: dict, local: list, opts: dict) -> list[dict]:
    out: list[dict] = []
    add = lambda level, name, detail="": out.append(_check("droplet", None, level, name, detail))  # noqa: E731
    try:
        cfg = load_config(rc, opts["target"])
    except (click.ClickException, click.UsageError, KeyError, ValueError) as exc:
        add(FAIL, "rc readable", f"[{opts['target']}]: {exc}")
        return out
    try:
        mode = deployment_mode(cfg)
    except click.UsageError:  # a mode this CLI does not deploy to (gitlab-pages, …): not a droplet either
        mode = (cfg.get("DEPLOYMENT") or "").strip().lower()
    ip = (cfg.get("DROPLET_IP") or "").strip()
    if mode != "droplet":
        add(SKIP, "deploys to a droplet", f"no droplet — DEPLOYMENT = {mode}" + (" (DigitalOcean App Platform)" if mode == "app-platform" else ""))
        if ip:
            add(WARN, "DROPLET_IP unused", f"DROPLET_IP is set but DEPLOYMENT = {mode}: leftover from a droplet that may still be billed")
        return out
    if not ip or "__FILL_ME" in ip:
        add(FAIL, "DROPLET_IP", f"DEPLOYMENT = droplet but [{opts['target']}] has no DROPLET_IP"
                                + (" (still __FILL_ME__)" if ip else ""))
        return out
    add(OK, "DROPLET_IP", ip)

    domain = (cfg.get("ROOT_DOMAIN") or cfg.get("APP_DOMAIN") or "").strip()
    if domain and "__FILL_ME" not in domain and not domain.endswith(".local"):
        for host in (domain, f"api.{domain}"):
            try:
                got = sorted({a[4][0] for a in socket.getaddrinfo(host, 443, socket.AF_INET)})
            except socket.gaierror:
                add(WARN, f"DNS {host}", "does not resolve")
                continue
            if ip in got:
                add(OK, f"DNS {host}", f"→ {ip}")
            elif all(_proxied(a) for a in got):
                add(SKIP, f"DNS {host}", f"→ {', '.join(got)}: behind Cloudflare / App Platform, the droplet's IP cannot show")
            else:
                add(WARN, f"DNS {host}", f"→ {', '.join(got)}, not the droplet ({ip})")

    try:
        socket.create_connection((ip, 22), timeout=8).close()
    except OSError as exc:
        add(FAIL, "reachable (ssh port)", f"{ip}:22 — {exc.__class__.__name__}: the droplet is down, gone, or firewalled")
        return out
    add(OK, "reachable (ssh port)")

    try:
        pkey = load_private_key(cfg)
    except click.ClickException as exc:
        add(FAIL, "ssh key", str(exc.message)[:160])
        return out
    password = cfg.get("DROPLET_PASSWORD") or ""
    if pkey is None and not password:
        add(FAIL, "ssh key", "no DROPLET_SSH_KEY_B64 / DROPLET_SSH_KEY_PATH (and no password)")
        return out
    client = paramiko.SSHClient()
    trust_on_first_use(client)
    try:
        kw = dict(hostname=ip, username=cfg.get("DROPLET_USER") or "root", timeout=15, banner_timeout=15, auth_timeout=15)
        if pkey is not None:
            kw.update(pkey=pkey, look_for_keys=False, allow_agent=False)
        if password:
            kw["password"] = password
        client.connect(**kw)
    except paramiko.AuthenticationException:
        add(FAIL, "ssh login", f"{kw['username']}@{ip} refused the rc's key")
        return out
    except paramiko.BadHostKeyException as exc:
        add(FAIL, "ssh host key", changed_host_key_message(ip, exc)[:240])
        return out
    except (paramiko.SSHException, OSError) as exc:
        add(FAIL, "ssh login", f"{exc.__class__.__name__}: {exc}"[:160])
        return out
    add(OK, "ssh login", kw["username"])
    try:
        def run(cmd: str) -> str:
            _, so, _ = client.exec_command(cmd, timeout=30)
            return so.read().decode(errors="replace")

        rows = [line.split("\t", 1) for line in run("docker ps -a --format '{{.Names}}\t{{.Status}}' 2>/dev/null").splitlines() if "\t" in line]
        if not rows:
            add(FAIL, "containers", "no containers (or no docker) — nothing is deployed here")
        else:
            bad = [n for n, st in rows if st.startswith("Restarting") or "(unhealthy)" in st]
            dead = [n for n, st in rows if st.startswith("Exited") and not st.startswith("Exited (0)")]
            up = sum(1 for _, st in rows if st.startswith("Up"))
            if bad:
                add(FAIL, "containers healthy", f"restarting/unhealthy: {', '.join(sorted(bad)[:8])}")
            else:
                add(OK, "containers healthy", f"{up} up")
            if dead:
                add(WARN, "containers exited", f"exited with an error: {', '.join(sorted(dead)[:8])}")
        df = run("df -P / | tail -1").split()
        if len(df) >= 5 and df[4].rstrip("%").isdigit():
            used = int(df[4].rstrip("%"))
            add(FAIL if used >= 90 else WARN if used >= 80 else OK, "disk", f"{used}% of / used")
    finally:
        client.close()

    if domain and "__FILL_ME" not in domain and not domain.endswith(".local"):
        try:
            r = requests.get(f"https://{domain}", timeout=15, allow_redirects=True)
            add(OK if r.status_code < 500 else FAIL, f"https {domain}", str(r.status_code))
        except requests.RequestException as exc:
            add(FAIL, f"https {domain}", exc.__class__.__name__)
    return out


# Cloudflare's published ranges (DigitalOcean App Platform's ingress sits on them too)
_PROXY_NETS = [ipaddress.ip_network(n) for n in (
    "173.245.48.0/20", "103.21.244.0/22", "103.22.200.0/22", "103.31.4.0/22", "141.101.64.0/18", "108.162.192.0/18",
    "190.93.240.0/20", "188.114.96.0/20", "197.234.240.0/22", "198.41.128.0/17", "162.158.0.0/15", "104.16.0.0/13",
    "104.24.0.0/14", "172.64.0.0/13", "131.0.72.0/22")]


def _proxied(addr: str) -> bool:
    try:
        return any(ipaddress.ip_address(addr) in n for n in _PROXY_NETS)
    except ValueError:
        return False


SUBJECTS = {"rc": _rc_subject, "droplet": _droplet_subject}


# ── the report ──────────────────────────────────────────────────────────────────────────────

def _check(subject: str, scope: str | None, level: str, name: str, detail: str = "") -> dict:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return {"id": ".".join(p for p in (subject, scope, slug) if p), "level": level, "check": name, "detail": detail}


def _summary(entries: list[dict]) -> dict:
    checks = [c for e in entries for c in e["checks"]]
    return {"fails": sum(c["level"] == FAIL for c in checks), "warnings": sum(c["level"] == WARN for c in checks),
            "skipped": sum(c["level"] == SKIP for c in checks), "checks": len(checks), "rcs": len(entries)}


def _repo_info(root: Path) -> dict:
    def git(*a):
        r = _git(list(a), root)
        return r.stdout.strip() if r.returncode == 0 else None
    remote = re.sub(r"//[^/@]+@", "//", git("remote", "get-url", "origin") or "")  # never a credential
    return {"name": root.name, "remote": remote or None, "head": git("rev-parse", "HEAD"),
            "branch": git("rev-parse", "--abbrev-ref", "HEAD")}


def _cli_version() -> str | None:
    try:
        from importlib.metadata import version
        return version("operationsdo-cli")
    except Exception:  # noqa: BLE001
        return None


def build_document(subject: str, level: str, root: Path, entries: list[dict]) -> dict:
    return {"schema": SCHEMA, "schema_version": SCHEMA_VERSION, "kind": subject, "level": level,
            "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "cli_version": _cli_version(), "repo": _repo_info(root), "summary": _summary(entries), "rcs": entries}


def to_markdown(doc: dict) -> str:
    icon = {FAIL: "✗", WARN: "⚠", OK: "✓", SKIP: "–"}
    r, sm = doc["repo"], doc["summary"]
    lines = [f"# health: {doc['kind']} ({doc['level']}) — {r['name']}", "",
             f"- generated: {doc['generated_at']} · operationsdo-cli {doc.get('cli_version') or '?'} · "
             f"format {doc['schema']} v{doc['schema_version']}",
             f"- repo: {r.get('remote') or r['name']} @ {(r.get('head') or '?')[:10]} ({r.get('branch') or '?'})",
             f"- result: **{sm['fails']} failing, {sm['warnings']} warning(s)**, {sm['skipped']} not applicable, "
             f"across {sm['rcs']} rc(s), {sm['checks']} checks", ""]
    for e in doc["rcs"]:
        lines += [f"## `{e['rc']}`", "", f"client: `{e.get('client') or '?'}`" + (f" · parent: `{e['parent']}`" if e.get("parent") else ""), "",
                  "| | check | detail |", "|---|---|---|"]
        for c in sorted(e["checks"], key=lambda c: ORDER[c["level"]]):
            lines.append(f"| {icon[c['level']]} | {c['check']} | {(c['detail'] or '').replace('|', '\\|')} |")
        lines.append("")
    return "\n".join(lines)


def save_report(root: Path, doc: dict) -> Path:
    stamp = doc["generated_at"].replace(":", "").replace("-", "")[:15] + "Z"
    folder = root / "devops" / "operationsdo" / "health" / doc["kind"]
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{stamp}.json").write_text(json.dumps(doc, indent=2) + "\n")
    (folder / f"{stamp}.md").write_text(to_markdown(doc))
    return folder / f"{stamp}.json"


def submit_report(doc: dict, by_client: dict[str, tuple[dict, list[dict]]], api_override: str | None) -> list[str]:
    """One revision per client, each with only that client's rcs, sent with that rc's own key."""
    lines = []
    for slug, (ident, entries) in by_client.items():
        api = (api_override or ident["api"]).rstrip("/").removesuffix("/api/v1")
        part = {**doc, "rcs": entries, "summary": _summary(entries)}
        headers = {"X-API-Key": ident["key"]} if ident["key"].startswith("ops_") else {"SAAS-TOKEN": ident["key"]}
        try:
            r = requests.post(f"{api}/api/v1/clients/{slug}/health-reports", json=part, headers=headers, timeout=60)
            body = r.json() if r.content else {}
            if r.status_code >= 400 or body.get("error"):
                lines.append(f"{MARK[WARN]} {slug}: not saved — {r.status_code} {body.get('ui_message') or body.get('message') or ''}".rstrip())
            else:
                lines.append(f"{MARK[OK]} {slug}: saved as revision {body['data']['id'][:8]} on {api}")
        except (requests.RequestException, ValueError) as exc:
            lines.append(f"{MARK[WARN]} {slug}: not saved — {exc.__class__.__name__}")
    return lines


def run_subject(subject: str, opts: dict) -> tuple[int, int]:
    """Check every rc of the repo for one subject, print, save, submit → (fails, warnings)."""
    root, real, examples = find_rcs(opts["directory"].resolve())
    if root is None:
        raise click.UsageError("No .operationsdorc here or above (devops/operationsdo, devops/*/operationsdo, .operationsdorc).")
    report: list[dict] = []
    by_client: dict[str, tuple[dict, list[dict]]] = {}
    for rc in real:
        if ".bak" in rc.name:
            continue
        local, ident = check_local(rc, root)
        if subject != "rc" and ident and ident.get("key") and not opts["offline"]:
            find_client(ident, opts["api_url"])  # only to know which client the report is filed under
        entry = {"rc": os.path.relpath(rc, root),
                 "client": (ident or {}).get("slug") or (ident or {}).get("app_client") or (ident or {}).get("client_id") or None,
                 "parent": (ident or {}).get("parent_slug") or (ident or {}).get("app_parent") or None,
                 "checks": SUBJECTS[subject](rc, root, ident, local, opts)}
        if subject == "rc":  # check_remote resolves the slug as it goes
            entry["client"] = (ident or {}).get("slug") or entry["client"]
            entry["parent"] = (ident or {}).get("parent_slug") or entry["parent"]
        report.append(entry)
        if ident and ident.get("slug") and ident.get("key"):
            by_client.setdefault(ident["slug"], (ident, []))[1].append(entry)
    if subject == "rc":  # an .example with no real rc beside it: an app nobody set up on this machine
        for ex in examples:
            if not ex.with_name(ex.name.removesuffix(".example")).exists():
                report.append({"rc": os.path.relpath(ex, root), "client": None, "parent": None, "checks": [
                    _check("rc", "local", WARN, "real rc",
                           "only the .example exists — this app has no rc here (cp it, fill it; or it belongs to another checkout)")]})
    doc = build_document(subject, opts["level"], root, report)
    saved = None if opts["no_save"] else save_report(root, doc)
    submitted = [] if (opts["offline"] or opts["no_submit"]) else submit_report(doc, by_client, opts["api_url"])
    sm = doc["summary"]
    if opts["as_json"]:
        click.echo(json.dumps(doc, indent=2))
        return sm["fails"], sm["warnings"]
    click.echo(click.style(f"{subject} · {root}", bold=True))
    for r in report:
        shown = [c for c in r["checks"] if opts["verbose"] or c["level"] != OK]
        passed = sum(1 for c in r["checks"] if c["level"] == OK)
        click.echo(f"\n  {r['rc']}" + (f"  [{r['client']}]" if r.get("client") else "") + click.style(f"  ({passed} ok)", dim=True))
        for c in sorted(shown, key=lambda c: ORDER[c["level"]]):
            click.echo(f"    {MARK[c['level']]} {c['check']}" + (f" — {c['detail']}" if c["detail"] else ""))
    click.echo(f"\n{sm['fails']} failing, {sm['warnings']} warning(s) across {sm['rcs']} rc(s)"
               + (f", {sm['skipped']} not applicable" if sm["skipped"] else "")
               + ("" if not opts["offline"] else " (offline: operations.do not asked)"))
    if saved:
        click.echo(f"saved: {os.path.relpath(saved, Path.cwd())} (+ .md)")
    for line in submitted:
        click.echo(line)
    return sm["fails"], sm["warnings"]


# ── commands ────────────────────────────────────────────────────────────────────────────────

def _options(f, directory_arg: bool = True):
    dir_opt = (click.argument("directory", default=".", type=click.Path(exists=True, file_okay=False, path_type=Path))
               if directory_arg else  # a group cannot take a positional: `health rc` would read "rc" as it
               click.option("-C", "--directory", default=".", type=click.Path(exists=True, file_okay=False, path_type=Path),
                            help="The repo to check (default: here)."))
    for opt in reversed([
        dir_opt,
        click.option("--level", type=click.Choice(LEVELS), default="basic", show_default=True, help="How deep to look."),
        click.option("--offline", is_flag=True, help="Do not ask operations.do (and do not submit)."),
        click.option("--api-url", default=None, help="Ask this operations.do instead of each rc's OPERATIONS_API_URL."),
        click.option("--strict", is_flag=True, help="Warnings fail too (exit 1)."),
        click.option("-v", "--verbose", is_flag=True, help="Print passing checks as well."),
        click.option("--no-save", is_flag=True, help="Do not write devops/operationsdo/health/<subject>/<time>.{json,md}."),
        click.option("--no-submit", is_flag=True, help="Do not save the report to operations.do."),
        click.option("--json", "as_json", is_flag=True),
    ]):
        f = opt(f)
    return f


def _finish(totals: list[tuple[int, int]], strict: bool):
    fails = sum(f for f, _ in totals)
    warns = sum(w for _, w in totals)
    if fails or (strict and warns):
        raise SystemExit(1)


@click.group("health", invoke_without_command=True)
@lambda f: _options(f, directory_arg=False)
@click.option("--target", default="production", show_default=True, help="droplet: the rc section to read.")
@click.pass_context
def health_group(ctx, **opts):
    """Is this repo's setup sound? With no subject: every subject, one report each.

    \b
      operationsdo health                  rc, then droplet
      operationsdo health rc               the rc files and operations.do
      operationsdo health droplet          the droplets the rcs deploy to
      operationsdo health rc --strict      CI: warnings fail too
    """
    if ctx.invoked_subcommand:
        return
    totals = []
    for i, subject in enumerate(SUBJECTS):
        if i and not opts["as_json"]:
            click.echo("\n" + "─" * 60)
        totals.append(run_subject(subject, opts))
    _finish(totals, opts["strict"])


@health_group.command("rc")
@_options
def health_rc(**opts):
    """Every rc complete, and operations.do agrees (client, parent, stored rc, GitLab binding, webhook)."""
    _finish([run_subject("rc", {**opts, "target": "production"})], opts["strict"])


@health_group.command("droplet")
@_options
@click.option("--target", default="production", show_default=True, help="The rc section to read.")
def health_droplet(**opts):
    """Every rc's droplet: there, reachable, logged into with the rc's key, containers healthy, disk,
    DNS pointing at it, https answering. An rc that deploys elsewhere says "no droplet"."""
    _finish([run_subject("droplet", opts)], opts["strict"])


# `operationsdo rc health basic` — the 0.41.0 spelling, kept for one release
@click.group("health")
def rc_health_legacy_group():
    """Moved: `operationsdo health rc`."""


@rc_health_legacy_group.command("basic", hidden=False)
@_options
def legacy_basic(**opts):
    """Moved to `operationsdo health rc` (this spelling goes in the next release)."""
    click.echo(click.style("`operationsdo rc health basic` is now `operationsdo health rc`.", fg="yellow"), err=True)
    _finish([run_subject("rc", {**opts, "target": "production"})], opts["strict"])
