"""``operationsdo client`` — keep an app's ``.operationsdorc`` and operations.do in step.

Today the rc in the repo is the source of truth and operations.do holds an
encrypted copy. Later that flips: operationsdo becomes authoritative and the repo (or the
CI runner) takes its copy from there. These commands work in both directions on
purpose, so the migration is a change of habit rather than a change of tooling.

    operationsdo client push        # repo rc  -> operations.do  (today)
    operationsdo client pull        # operations.do -> repo rc   (later, or to recover)
    operationsdo client status      # do they agree, and which master key wraps it
    operationsdo client list        # what operations.do knows about

The rc never touches disk unencrypted on the way through: push reads the local
file, sends it over TLS, and operationsdo encrypts it under that client's data key before
it is written. Pull is the reverse, and refuses to overwrite a differing local
file unless you say so — the whole point of a sync tool is that it does not
silently pick a winner.

Authentication is the operations.do API token, from ``OPERATIONS_API_KEY`` in the
rc (the same one ``operationsdo api health`` uses) or ``--token``.
"""

from __future__ import annotations

import os
import difflib
import hashlib
import json
from pathlib import Path

import click

from operations.commands import client_health
from operations.commands.client_scope import run_scope
from operations.ops_api import Api
import requests

DEFAULT_API = "https://api.operations.do/api/v1"

#: The rc is a few kilobytes; anything vastly larger is a mistaken path.
MAX_RC_BYTES = 512 * 1024


def _api_base(config: dict, override: str | None = None) -> str:
    return (override or config.get("OPERATIONS_API_URL") or DEFAULT_API).rstrip(
        "/"
    ).removesuffix("/api/v1") + "/api/v1"


#: The rc identifies the client it belongs to. CI runs `operationsdo client pull` inside
#: a repo with no idea which client that repo is, and hardcoding the slug into
#: every .gitlab-ci.yml is the kind of duplication that goes stale silently.
#:
#: An id is preferred over a slug because a slug can be renamed; both are
#: accepted so an rc written by hand stays valid.
CLIENT_ID_KEYS = ("OPERATIONS_CLIENT_ID", "OPERATIONS_CLIENT")


def _client_ref(config: dict, explicit: str | None) -> str:
    """Which client this command acts on: the argument, else the rc's own id."""
    if explicit:
        return explicit
    for key in CLIENT_ID_KEYS:
        value = (config.get(key) or "").strip()
        if value:
            return value
    raise click.ClickException(
        "No client specified and the rc does not name one. Either pass the slug:\n"
        "    operationsdo client pull <slug>\n"
        f"or add its identity to the rc so CI needs no argument:\n"
        f"    {CLIENT_ID_KEYS[0]}=<client id or slug>"
    )


def _announce_target(base: str) -> None:
    """Say which operations.do is being addressed, every time.

    This is not decoration. OPERATIONS_API_URL in the operationsdo rc points at
    http://localhost:7010 — the local dev backend — and that backend is wired to
    the PRODUCTION database while having no master key mounted. So a sync run
    from a developer's machine silently wrote to production rows and encrypted
    them under the legacy NEXTAUTH_SECRET key. Thirteen clients were stored that
    way before anyone noticed, and the only symptom was `operationsdo client keys`
    disagreeing with curl about which key was primary.

    A tool that talks to production or to localhost depending on a config value
    must say which, on every command.
    """
    host = base.removesuffix("/api/v1")
    if "localhost" in host or "127.0.0.1" in host:
        click.echo(click.style(
            f"target: {host}  ← LOCAL backend. It may be wired to the production "
            "database with no master key: values written here are encrypted under "
            "the legacy key. Use --api-url https://api.operations.do for the real one.",
            fg="yellow"), err=True)
    else:
        click.echo(click.style(f"target: {host}", fg="cyan"), err=True)


def _headers(config: dict, token: str | None) -> dict:
    """Pick the right header for whichever credential we have.

    An ``ops_`` key is an account API key and goes in X-API-Key; anything else
    is a NextAuth session token and goes in SAAS-TOKEN. The routes accept both,
    because a human at a terminal has a session and a pipeline has a key, and
    putting a session token in a CI variable is the wrong answer to that.
    """
    # rc key first; else the short-lived key `operationsdo admin token -- …` put in the environment
    token = (token or config.get("OPERATIONS_API_KEY") or config.get("SAAS_TOKEN")
             or (os.environ.get("OPERATIONS_ADMIN_TOKEN") or "").strip() or None)
    if not token:
        raise click.ClickException(
            "No operations.do credential. Put OPERATIONS_API_KEY in the rc "
            "(`ops_...`, scoped clients:read/clients:write), or pass --token."
        )
    header = "X-API-Key" if token.startswith("ops_") else "SAAS-TOKEN"
    return {header: token, "Content-Type": "application/json"}


def _read_rc(path: Path) -> str:
    if not path.is_file():
        raise click.ClickException(f"No rc at {path}. Pass --rc to point at one.")
    if path.stat().st_size > MAX_RC_BYTES:
        raise click.ClickException(
            f"{path} is larger than {MAX_RC_BYTES // 1024} KB — that is not an rc."
        )
    return path.read_text(encoding="utf-8")


def _digest(text: str) -> str:
    """A fingerprint for comparison that reveals nothing about the contents."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]


def _request(method: str, url: str, headers: dict, payload: dict | None = None):
    try:
        resp = requests.request(
            method, url, headers=headers,
            data=json.dumps(payload) if payload is not None else None,
            timeout=60,
        )
    except requests.RequestException as exc:
        raise click.ClickException(f"Could not reach operations.do: {exc}") from exc
    if resp.status_code == 401:
        raise click.ClickException(
            "operations.do rejected the token. Check OPERATIONS_API_KEY in the rc."
        )
    body = {}
    try:
        body = resp.json()
    except ValueError:
        pass
    if resp.status_code >= 400 or body.get("error"):
        message = body.get("message") or body.get("ui_message") or resp.text[:200]
        raise click.ClickException(f"operations.do: {message}")
    return body.get("data")


class ClientGroup(click.Group):
    """`client <command>` as before; `client <client> …` when the first word is not a command."""

    def resolve_command(self, ctx, args):
        if args and not args[0].startswith("-") and (args[0] not in self.commands or self.commands[args[0]].hidden):
            if args[1:2] == ["health"]:
                action = args[2] if len(args) > 2 and args[2] in client_health.ACTIONS else None
                name = f"health-{action}" if action else "health"
                return name, self.commands[name], [args[0], *args[3 if action else 2:]]
            return "scope", self.commands["scope"], list(args)
        return super().resolve_command(ctx, args)

    def format_usage(self, ctx, formatter):
        formatter.write_usage(ctx.command_path, "[COMMAND | <client> [health|costs|subapps|unassigned|refresh] ...]")


@click.group("client", cls=ClientGroup)
def client_group():
    """Sync an app's .operationsdorc with its operations.do client — and see one client's structure and cost.

    \b
    operationsdo client <client> health [--saved|--strict|--json]   is it up: machines, apps, certificates
    operationsdo client <client> health incidents|watch|cleanup|restart <machine>
    operationsdo client <client>                                sub-apps with their monthly cost
    operationsdo client <client> costs [--refresh]              every resource with its cost
    operationsdo client <client> subapps [<sub-app> [apps [<app> components]]]
    operationsdo client <client> subapps <sub-app> assign app|database|droplet <name> [--cluster C]
    operationsdo client <client> unassigned                     what no client owns (account-wide key)
    operationsdo client <client> refresh                        re-read the DigitalOcean account
    """


@client_group.command("scope", hidden=True)
@click.argument("client_ref")
@click.argument("words", nargs=-1)
@click.option("--token", default=None, help="operations.do API token.")
@click.option("--api-url", "api_url", default=None, help="Override OPERATIONS_API_URL.")
@click.option("--json", "as_json", is_flag=True)
@click.option("--refresh", is_flag=True, help="Re-read the DigitalOcean account first (read-only there).")
@click.option("--cluster", default=None, help="assign database: the cluster it lives on.")
@click.option("--engine", default=None, help="assign database: pg (default) | mysql | redis | valkey.")
@click.pass_context
def client_scope(ctx, client_ref, words, token, api_url, as_json, refresh, cluster, engine):
    """One client: its sub-apps, their resources and monthly cost (see `operationsdo client --help`)."""
    config = ctx.obj.get("config") or {}
    base = _api_base(config, api_url)
    _announce_target(base)
    headers = _headers(config, token)

    def api(method, path, payload=None):
        return _request(method, f"{base}{path}", headers, payload)

    run_scope(api, client_ref, words, as_json=as_json, refresh=refresh, cluster=cluster, engine=engine)


def _health_api(config: dict, token: str | None, api_url: str | None) -> Api:
    base = _api_base(config, api_url)
    _announce_target(base)
    headers = _headers(config, token)
    return Api(base, headers.get("X-API-Key") or headers["SAAS-TOKEN"])


client_health.register(client_group, _health_api)


@client_group.command("list")
@click.option("--token", default=None, help="operations.do API token.")
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL (e.g. https://api.operations.do).")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def list_clients(ctx, token, as_json, api_url):
    """What operations.do knows about."""
    config = ctx.obj.get("config") or {}
    base = _api_base(config, api_url)
    _announce_target(base)
    data = _request("GET", f"{base}/user/clients", _headers(config, token))
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    if not data:
        click.echo("No clients on this operations.do install.")
        return
    click.echo(f"{'SLUG':22s} {'NAME':26s} {'RC':4s} {'KEY':6s} SYNCED")
    for row in data:
        counts = row.get("counts") or {}
        click.echo(
            f"{row['slug'][:22]:22s} {(row.get('name') or '')[:26]:26s} "
            f"{'yes' if row.get('rc_stored') else 'no':4s} "
            f"{(row.get('dek_key_version') or '-'):6s} "
            f"{(row.get('last_synced_at') or '')[:19]}"
            f"   ({counts.get('services', 0)}s/{counts.get('databases', 0)}db/"
            f"{counts.get('domains', 0)}d)"
        )


@client_group.command("tree")
@click.option("--token", default=None, help="operations.do API token.")
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL (e.g. https://api.operations.do).")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def tree(ctx, token, api_url, as_json):
    """Show clients as a tree — suites with their sub-applications underneath.

    `operationsdo client list` is the flat inventory. This is the same data arranged the
    way the estate is actually shaped: examplesuite is not a deployable thing,
    it is the name for shopapp and its siblings, and a parent's counts are the
    total of what its children hold.
    """
    config = ctx.obj.get("config") or {}
    base = _api_base(config, api_url)
    _announce_target(base)
    rows = _request("GET", f"{base}/user/clients", _headers(config, token)) or []
    if as_json:
        click.echo(json.dumps(rows, indent=2))
        return
    if not rows:
        click.echo("No clients on this operations.do install.")
        return

    by_parent: dict[str | None, list] = {}
    for row in rows:
        by_parent.setdefault(row.get("parent_id"), []).append(row)

    def counts(row):
        totals = row.get("rollup") or row.get("counts") or {}
        return (f"{totals.get('services', 0)}s/{totals.get('databases', 0)}db/"
                f"{totals.get('domains', 0)}d/{totals.get('hosts', 0)}h")

    def walk(parent_id, prefix="", root=True):
        siblings = sorted(by_parent.get(parent_id, []), key=lambda r: r["slug"])
        for index, row in enumerate(siblings):
            last = index == len(siblings) - 1
            children = by_parent.get(row["id"], [])
            # Roots are listed flush left with no connector, so nothing above
            # them needs a vertical rule carried down to their children.
            label = row["slug"] if root else f"{prefix}{'└─ ' if last else '├─ '}{row['slug']}"
            suffix = "  (suite)" if children else ""
            click.echo(f"{label:32s} {counts(row):18s} "
                       f"{'rc' if row.get('rc_stored') else '--':4s}{suffix}")
            # Below a root: plain indent. Deeper: a non-last sibling still needs
            # its rule beside its children, or the branch reads as ended.
            child_prefix = "   " if root else prefix + ("   " if last else "│  ")
            walk(row["id"], child_prefix, root=False)

    # Roots are anything whose parent is absent from this account's list.
    known = {row["id"] for row in rows}
    for row in rows:
        if row.get("parent_id") and row["parent_id"] not in known:
            by_parent.setdefault(None, []).append(row)

    click.echo(f"{'CLIENT':32s} {'INVENTORY':18s} RC")
    walk(None)


@client_group.command("create")
@click.argument("name")
@click.option("--slug", default=None, help="Defaults to a slugified NAME.")
@click.option("--parent", default=None,
              help="Slug or id of the client this is a sub-application of.")
@click.option("--description", default=None)
@click.option("--rc", "rc_path", default=None, type=click.Path(path_type=Path),
              help="Seed the inventory from this rc in the same call.")
@click.option("--target", default="production", show_default=True)
@click.option("--token", default=None)
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL.")
@click.pass_context
def create(ctx, name, slug, parent, description, rc_path, target, token, api_url):
    """Create a client, optionally as a sub-application of another.

        operationsdo client create ExampleSuite --slug examplesuite
        operationsdo client create ShopApp --parent examplesuite \\
            --rc devops/operationsdo/shopapp.operationsdorc

    A sub-application is a full client in every respect — its own rc, its own
    inventory, its own encryption key. The parent only groups them.
    """
    config = ctx.obj.get("config") or {}
    headers = _headers(config, token)
    base = _api_base(config, api_url)

    payload = {"name": name, "rc_target": target}
    if slug:
        payload["slug"] = slug
    if parent:
        payload["parent"] = parent
    if description:
        payload["description"] = description
    if rc_path:
        payload["rc_text"] = _read_rc(rc_path)
        payload["rc_source"] = str(rc_path)

    data = _request("POST", f"{base}/user/clients", headers, payload)
    where = f" under {data['parent_slug']}" if data.get("parent_slug") else ""
    click.echo(click.style("✓ ", fg="green") + f"created {data['slug']}{where}")
    summary = data.get("sync")
    if summary:
        click.echo(f"   services {summary['services']} · databases {summary['databases']} "
                   f"· domains {summary['domains']} · hosts {summary['hosts']}")


@client_group.command("delete")
@click.argument("slug")
@click.option("--confirm", default=None, help="The slug again, instead of typing it.")
@click.option("--token", default=None)
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL.")
@click.pass_context
def delete(ctx, slug, confirm, token, api_url):
    """Delete an EMPTY client. It cannot be undone.

        operationsdo client delete oldshop

    operations.do refuses a client that still holds anything (sub-applications, machines, databases,
    domains, a stored rc, members, …) and says what. Needs a key with clients:write.
    """
    config = ctx.obj.get("config") or {}
    headers = _headers(config, token)
    base = _api_base(config, api_url)
    _announce_target(base)

    clients = _request("GET", f"{base}/user/clients", headers) or []
    client = next((c for c in clients if c["slug"] == slug), None)
    if client is None:
        raise click.ClickException(f"No client {slug!r} on operations.do.")
    if confirm is None:
        confirm = click.prompt(f"Deleting {client['name']} cannot be undone. Type {slug} to confirm")
    if confirm != slug:
        raise click.ClickException("That is not its slug; nothing was deleted.")
    _request("DELETE", f"{base}/user/clients/{client['id']}", headers)
    click.echo(click.style("✓ ", fg="green") + f"deleted {slug}")


@client_group.command("set-parent")
@click.argument("slug")
@click.argument("parent", required=False)
@click.option("--detach", is_flag=True, help="Promote to a top-level client.")
@click.option("--token", default=None)
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL.")
@click.pass_context
def set_parent(ctx, slug, parent, detach, token, api_url):
    """Move a client under a parent, or promote it back to the top.

        operationsdo client set-parent shopapp examplesuite
        operationsdo client set-parent shopapp --detach

    Nothing about the client's inventory, rc or keys moves — it gains or loses
    a parent, and that is all. Which is why an app that already exists as its
    own client needs no migration to become a sub-application.
    """
    if not parent and not detach:
        raise click.ClickException("Give a PARENT, or pass --detach.")
    config = ctx.obj.get("config") or {}
    headers = _headers(config, token)
    base = _api_base(config, api_url)
    _announce_target(base)

    clients = _request("GET", f"{base}/user/clients", headers) or []
    client = next((c for c in clients if c["slug"] == slug), None)
    if client is None:
        raise click.ClickException(f"No client {slug!r} on operations.do.")

    data = _request("PUT", f"{base}/user/clients/{client['id']}/parent", headers,
                    {"parent": None if detach else parent})
    if data.get("parent_slug"):
        click.echo(click.style("✓ ", fg="green") +
                   f"{data['slug']} is now under {data['parent_slug']}")
    else:
        click.echo(click.style("✓ ", fg="green") +
                   f"{data['slug']} is now a top-level client")


@client_group.command("move")
@click.argument("source")
@click.argument("target")
@click.option("--database", "databases", multiple=True,
              help="Database name to move; repeatable.")
@click.option("--domain", "domains", multiple=True, help="Domain fqdn to move; repeatable.")
@click.option("--service", "services", multiple=True, help="Service name to move; repeatable.")
@click.option("--host", "hosts", multiple=True, help="Host IP to move; repeatable.")
@click.option("--all", "move_all", is_flag=True, help="Move SOURCE's entire inventory.")
@click.option("--token", default=None)
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def move(ctx, source, target, databases, domains, services, hosts, move_all, token, api_url, yes):
    """Move resources from one client to another.

        operationsdo client move adsapp crawlerapp --database crawlerappprod
        operationsdo client move adsapp core --all

    Use this to split one client's inventory across two, or to shuffle a
    resource that ended up on the wrong one. To move a whole sub-application
    between suites, use `operationsdo client set-parent` instead — that carries its
    entire inventory with it and touches no resource rows at all.

    Refused as a whole if anything would collide with a resource the target
    already has, rather than moving part of the set.
    """
    config = ctx.obj.get("config") or {}
    headers = _headers(config, token)
    base = _api_base(config, api_url)
    _announce_target(base)

    clients = _request("GET", f"{base}/user/clients", headers) or []
    src = next((c for c in clients if c["slug"] == source), None)
    if src is None:
        raise click.ClickException(f"No client {source!r} on operations.do.")
    if not any(c["slug"] == target for c in clients):
        raise click.ClickException(f"No client {target!r} to move into.")

    # The API works in ids; humans work in names. Resolve via the overview.
    overview = _request("GET", f"{base}/user/clients/{src['id']}", headers) or {}

    def pick(key, wanted, label):
        rows = overview.get(key) or []
        if move_all:
            return [r["id"] for r in rows]
        chosen = []
        for want in wanted:
            match = next((r for r in rows if r.get(label) == want), None)
            if match is None:
                have = ", ".join(str(r.get(label)) for r in rows) or "none"
                raise click.ClickException(
                    f"{source} has no {key[:-1]} {want!r}. It has: {have}."
                )
            chosen.append(match["id"])
        return chosen

    payload = {
        "target": target,
        "databases": pick("databases", databases, "database_name"),
        "domains": pick("domains", domains, "fqdn"),
        "services": pick("services", services, "name"),
        "hosts": pick("hosts", hosts, "ip_address"),
    }
    total = sum(len(v) for k, v in payload.items() if k != "target")
    if not total:
        raise click.ClickException("Nothing selected. Name resources, or pass --all.")

    if not yes:
        click.echo(f"Move {total} resource(s) from {source} -> {target}.")
        click.confirm("Proceed?", abort=True)

    data = _request("POST", f"{base}/user/clients/{src['id']}/move", headers, payload)
    moved = ", ".join(f"{n} {k}" for k, n in (data.get("moved") or {}).items())
    click.echo(click.style("✓ ", fg="green") +
               f"{data['from']} -> {data['to']}: {moved}")


@client_group.command("push")
@click.argument("slug")
@click.option("--rc", "rc_path", default=".operationsdorc", show_default=True,
              type=click.Path(path_type=Path))
@click.option("--target", default="production", show_default=True,
              help="rc section to derive the inventory from.")
@click.option("--token", default=None)
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def push(ctx, slug, rc_path, target, token, yes, api_url):
    """Send this repo's rc to operations.do, which stores it encrypted.

    The rc is the source of truth today, so this is the direction that runs in
    CI: after a successful deploy, operations.do holds exactly what deployed.
    """
    config = ctx.obj.get("config") or {}
    headers = _headers(config, token)
    base = _api_base(config, api_url)
    _announce_target(base)
    rc_text = _read_rc(rc_path)

    clients = _request("GET", f"{base}/user/clients", headers) or []
    client = next((c for c in clients if c["slug"] == slug), None)
    if client is None:
        raise click.ClickException(
            f"No client {slug!r} on operations.do. Known: "
            f"{', '.join(sorted(c['slug'] for c in clients)) or 'none'}."
        )

    if not yes:
        click.echo(f"Push {rc_path} ({len(rc_text)} bytes, sha {_digest(rc_text)}) "
                   f"-> client {slug!r}.")
        click.echo("operations.do encrypts it under that client's own data key "
                   "before writing.")
        click.confirm("Proceed?", abort=True)

    summary = _request(
        "POST", f"{base}/user/clients/{client['id']}/sync", headers,
        {"rc_text": rc_text, "target": target,
         "rc_source": str(rc_path), "remember_source": True},
    )
    click.echo(click.style("✓ ", fg="green") + f"pushed to {slug}")
    click.echo(f"   services {summary['services']} · databases {summary['databases']} "
               f"· domains {summary['domains']} · hosts {summary['hosts']}")
    removed = sum(summary.get(k, 0) for k in
                  ("services_removed", "databases_removed", "domains_removed", "hosts_removed"))
    if removed:
        click.echo(f"   {removed} item(s) removed — the rc no longer mentions them")


@client_group.command("pull")
@click.argument("slug")
@click.option("--rc", "rc_path", default=".operationsdorc", show_default=True,
              type=click.Path(path_type=Path))
@click.option("--token", default=None)
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL.")
@click.option("--force", is_flag=True,
              help="Overwrite a local rc that differs from the stored one.")
@click.option("--stdout", "to_stdout", is_flag=True, help="Print instead of writing.")
@click.pass_context
def pull(ctx, slug, rc_path, token, force, to_stdout, api_url):
    """Fetch the stored rc from operations.do.

    For the world where operationsdo is authoritative, and for recovering a repo whose rc
    was lost. It refuses to clobber a differing local file without --force: a
    sync tool that silently picks a winner is how you lose the change you made
    ten minutes ago.
    """
    config = ctx.obj.get("config") or {}
    headers = _headers(config, token)
    base = _api_base(config, api_url)
    _announce_target(base)

    clients = _request("GET", f"{base}/user/clients", headers) or []
    client = next((c for c in clients if c["slug"] == slug), None)
    if client is None:
        raise click.ClickException(f"No client {slug!r} on operations.do.")

    data = _request("POST", f"{base}/user/clients/{client['id']}/rc", headers, {})
    rc_text = data["rc_text"]

    if to_stdout:
        click.echo(rc_text, nl=False)
        return

    if rc_path.exists():
        local = rc_path.read_text(encoding="utf-8")
        if local == rc_text:
            click.echo(f"{rc_path} already matches operations.do (sha {_digest(rc_text)}).")
            return
        if not force:
            diff = list(difflib.unified_diff(
                local.splitlines(), rc_text.splitlines(),
                fromfile=f"{rc_path} (local)", tofile=f"{slug} (operations.do)",
                lineterm="", n=1,
            ))
            # Values are redacted: the point is WHICH keys differ, and a diff of
            # an rc is a diff of credentials.
            click.echo(f"{rc_path} differs from the stored rc:")
            for line in diff[:40]:
                if line.startswith(("+++", "---", "@@")):
                    click.echo(f"  {line}")
                elif line.startswith(("+", "-")) and "=" in line:
                    click.echo(f"  {line[0]} {line[1:].split('=', 1)[0]}=<redacted>")
            raise click.ClickException("Refusing to overwrite. Re-run with --force.")

    rc_path.write_text(rc_text, encoding="utf-8")
    rc_path.chmod(0o600)
    click.echo(click.style("✓ ", fg="green") +
               f"wrote {rc_path} ({len(rc_text)} bytes, mode 600, sha {_digest(rc_text)})")


@client_group.command("status")
@click.argument("slug")
@click.option("--rc", "rc_path", default=".operationsdorc", show_default=True,
              type=click.Path(path_type=Path))
@click.option("--token", default=None)
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL.")
@click.pass_context
def status(ctx, slug, rc_path, token, api_url):
    """Do the repo's rc and the stored copy agree?

    Compared by digest rather than by content, so the answer is visible without
    either copy being printed. Exits non-zero when they diverge, so CI can use it.
    """
    config = ctx.obj.get("config") or {}
    headers = _headers(config, token)
    base = _api_base(config, api_url)
    _announce_target(base)

    clients = _request("GET", f"{base}/user/clients", headers) or []
    client = next((c for c in clients if c["slug"] == slug), None)
    if client is None:
        raise click.ClickException(f"No client {slug!r} on operations.do.")

    click.echo(f"client {slug}")
    click.echo(f"  rc stored:     {'yes' if client.get('rc_stored') else 'no'}")
    click.echo(f"  wrapped by:    master {client.get('dek_key_version') or '-'}")
    click.echo(f"  last synced:   {client.get('last_synced_at') or 'never'}")

    if not rc_path.exists():
        click.echo(f"  local {rc_path}: missing")
        return
    local = _read_rc(rc_path)
    click.echo(f"  local sha:     {_digest(local)}")

    if not client.get("rc_stored"):
        click.echo(click.style("  DIVERGED: operations.do has no rc — run `operationsdo client push`.",
                               fg="yellow"))
        raise SystemExit(1)

    stored = _request("POST", f"{base}/user/clients/{client['id']}/rc", headers, {})["rc_text"]
    click.echo(f"  stored sha:    {_digest(stored)}")
    if stored == local:
        click.echo(click.style("  ✓ in sync", fg="green"))
    else:
        click.echo(click.style("  DIVERGED — `operationsdo client push` or `pull`.", fg="yellow"))
        raise SystemExit(1)


@client_group.command("keys")
@click.option("--token", default=None)
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL.")
@click.option("--stale-only", is_flag=True, help="Only clients not on the primary key.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def keys(ctx, token, stale_only, as_json, api_url):
    """Which master key protects each client's stored rc.

    `list` answers what exists and `tree` answers how it is arranged; this
    answers the question you have during a rotation and after an incident: whose
    configuration is encrypted under what, and what is still on an old key.

    The version that matters most is ``legacy``. A legacy-wrapped client is one
    whose rc is protected by the key derived from NEXTAUTH_SECRET — the scheme
    the keyring replaced. It reads fine today and becomes permanently unreadable
    the moment that secret is rotated, which is a thing you do after an incident,
    at exactly the moment you need the configuration most. Those are not
    "pending"; they are a live risk with a one-command fix.

    Exits non-zero when anything is off the primary key, so CI can gate on it.
    """
    config = ctx.obj.get("config") or {}
    headers = _headers(config, token)
    base = _api_base(config, api_url)
    _announce_target(base)

    status = _request("GET", f"{base}/user/clients/keys/status", headers) or {}
    clients = _request("GET", f"{base}/user/clients", headers) or []
    primary = status.get("primary_version", "?")
    stale_slugs = {c["slug"] for c in (status.get("needs_rotation") or [])}

    if as_json:
        click.echo(json.dumps({"primary": primary, "status": status,
                               "clients": clients}, indent=2))
        return

    by_slug = {c["slug"]: c for c in clients}
    rows = []
    for slug in sorted(by_slug):
        client = by_slug[slug]
        version = client.get("dek_key_version")
        if not client.get("rc_stored"):
            state, mark = "no rc", "-"
        elif version == primary:
            state, mark = "current", "ok"
        elif version == "legacy":
            state, mark = "LEGACY", "!!"
        else:
            state, mark = "stale", "!"
        if stale_only and mark in ("-", "ok"):
            continue
        rows.append((mark, slug, client.get("parent_slug") or "", version or "-", state,
                     (client.get("last_synced_at") or "")[:10]))

    click.echo(f"master keyring: primary {primary} · available "
               f"{', '.join(status.get('available_versions') or []) or '?'}")
    click.echo(f"{'':3s}{'CLIENT':22s} {'SUITE':14s} {'KEY':8s} {'STATE':9s} SYNCED")
    for mark, slug, parent, version, state, synced in rows:
        colour = {"!!": "red", "!": "yellow", "ok": "green"}.get(mark)
        line = f"{mark:3s}{slug:22s} {parent[:14]:14s} {version:8s} {state:9s} {synced}"
        click.echo(click.style(line, fg=colour) if colour else line)

    counts = status.get("by_version") or {}
    click.echo()
    click.echo(f"  {counts}")
    legacy = counts.get("legacy", 0)
    stale = len(stale_slugs)
    if legacy:
        click.echo(click.style(
            f"  {legacy} client(s) encrypted under the NEXTAUTH_SECRET-derived key. "
            "Rotating that secret makes them unreadable.", fg="red"))
    if stale:
        click.echo(f"  fix: operationsdo client rotate-keys   (re-wraps onto {primary}; "
                   "no rc is decrypted or rewritten)")
        raise SystemExit(1)
    click.echo(click.style("  ✓ every stored rc is on the primary key", fg="green"))


@client_group.command("rotate-keys")
@click.option("--token", default=None)
@click.option("--api-url", "api_url", default=None,
              help="Override OPERATIONS_API_URL.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def rotate_keys(ctx, token, yes, as_json, api_url):
    """Re-wrap every client's data key onto the current primary master key.

    Only the 32-byte data keys move; no rc is decrypted or rewritten. Safe to
    re-run — a client already on the primary is skipped — so an interrupted
    rotation is finished by running it again.

    The server verifies afterwards that every rc still decrypts and reports any
    that do not, because a rotation that quietly produced unreadable data would
    otherwise surface at a restore.
    """
    config = ctx.obj.get("config") or {}
    headers = _headers(config, token)
    base = _api_base(config, api_url)
    _announce_target(base)

    status = _request("GET", f"{base}/user/clients/keys/status", headers) or {}
    pending = status.get("needs_rotation") or []
    primary = status.get("primary_version", "?")
    if not pending:
        click.echo(f"Nothing to do — every stored rc is already on {primary}.")
        return

    if not yes:
        click.echo(f"Re-wrap {len(pending)} client(s) onto master {primary}:")
        for entry in pending:
            click.echo(f"  {entry['slug']} (currently {entry.get('version') or '-'})")
        click.echo("The rc files themselves are not touched.")
        click.confirm("Proceed?", abort=True)

    result = _request("POST", f"{base}/user/clients/keys/rotate", headers, {})
    if as_json:
        click.echo(json.dumps(result, indent=2))
        return

    click.echo(click.style("✓ ", fg="green") +
               f"re-wrapped {len(result['rotated'])} onto {result['primary_version']}")
    if result["rotated"]:
        click.echo(f"   {', '.join(result['rotated'])}")
    if result.get("already_current"):
        click.echo(f"   already current: {len(result['already_current'])}")
    if result.get("failed"):
        click.echo(click.style(f"   FAILED: {result['failed']}", fg="red"))
    if result.get("not_decryptable"):
        click.echo(click.style(
            f"   NOT DECRYPTABLE AFTER ROTATION: {result['not_decryptable']}", fg="red"))
        raise SystemExit(1)
    click.echo(f"   verified still decryptable: {len(result.get('verified_decryptable') or [])}")


# `operationsdo client key grant|revoke-scope|list` — scopes of an existing key.
from operations.commands.client_keys import key_group  # noqa: E402

client_group.add_command(key_group)
