"""`operationsdo client <client> …` — one client's structure, sub-apps, resources and monthly cost.

    operationsdo client mysuite                              sub-apps with their monthly cost
    operationsdo client mysuite costs [--refresh]            every resource with its cost, and the totals
    operationsdo client mysuite subapps                      the sub-apps
    operationsdo client mysuite subapps shop                 one sub-app: App Platform apps, droplets, databases
    operationsdo client mysuite subapps shop apps            its App Platform apps
    operationsdo client mysuite subapps shop apps shop-prod components
    operationsdo client mysuite subapps shop assign app shop-prod
    operationsdo client mysuite subapps shop assign database shopdb --cluster shared-pg
    operationsdo client mysuite subapps shop assign droplet 203.0.113.10
    operationsdo client mysuite unassigned                   what no client owns (account-wide key only)
    operationsdo client mysuite refresh                      re-read the DigitalOcean account into operations.do

The tree is the one operations.do keeps: a client (a suite) → its sub-apps (clients with a parent) → the
resources each owns. Which App Platform app a sub-app owns is REGISTERED in its rc
(``[app] app_platform = <name>``, or ``none``) or assigned by hand (``assign app``); databases, droplets
and domains come from the rc's values and from hand-made assignments.

Costs are operations.do's: invoice-matched where the latest DigitalOcean invoice names the resource,
list price otherwise, and each line says which. A shared database is split between the sub-apps that
claim it, so a suite's total counts every dollar once. Nothing here changes anything at DigitalOcean;
``assign`` only records ownership in operations.do (a manual row the rc sync never removes).
"""

from __future__ import annotations

import json

import click

#: What `assign <kind>` records, as operations.do's manual-resource kinds.
ASSIGN_KINDS = {"app": "services", "database": "databases", "droplet": "hosts"}


def usd(value) -> str:
    return "      —" if value is None else f"{value:7.2f}"


def resolve(rows: list[dict], ref: str, parent_id: str | None = None) -> dict:
    """A client by slug or id; with ``parent_id``, only among that client's sub-apps."""
    pool = [r for r in rows if parent_id is None or r.get("parent_id") == parent_id]
    for row in pool:
        if ref in (row.get("slug"), row.get("id")):
            return row
    where = "a sub-app of this client" if parent_id else "a client"
    known = ", ".join(sorted(r["slug"] for r in pool)) or "none"
    raise click.ClickException(f"{ref!r} is not {where}. Known: {known}")


def subapp_view(data: dict, slug: str) -> dict:
    for view in data.get("clients") or []:
        if view["slug"] == slug:
            return view
    raise click.ClickException(f"operations.do returned no costs for {slug!r}")


def print_summary(data: dict) -> None:
    root = data.get("client") or {}
    click.echo(f"{root.get('slug', '?')}  —  {usd(data.get('monthly_usd')).strip()} USD/month\n")
    click.echo(f"{'SUB-APP':22s} {'APP PLATFORM':26s} {'APPS':>8s} {'DROPLETS':>9s} {'DATABASES':>10s} {'TOTAL':>8s}")
    for view in data.get("clients") or []:
        if view["id"] == root.get("id") and not any(view["totals"][k] for k in ("apps", "droplets", "databases")):
            continue
        apps = ", ".join(a["name"] for a in view["apps"]) or ("none" if view["app_platform"] else "—")
        t = view["totals"]
        click.echo(f"{view['slug'][:22]:22s} {apps[:26]:26s} {usd(t['apps']):>8s} {usd(t['droplets']):>9s} "
                   f"{usd(t['databases']):>10s} {usd(view['rollup']['total']):>8s}")
    click.echo(f"{'':22s} {'':26s} {'':>8s} {'':>9s} {'TOTAL':>10s} {usd(data.get('monthly_usd')):>8s}")


def print_subapp(view: dict, indent: str = "") -> None:
    click.echo(f"{indent}{view['slug']}  —  {usd(view['totals']['total']).strip()} USD/month"
               + (f"  (App Platform: {view['app_platform']})" if view.get("app_platform") else ""))
    for app in view["apps"]:
        click.echo(f"{indent}  app {app['name']:32s} {usd(app['monthly_usd'])}")
        for comp in app["components"]:
            size = f"{comp.get('instance_size') or '-'}×{comp.get('instance_count') or 1}"
            click.echo(f"{indent}    {(comp.get('kind') or ''):8s} {comp['name'][:30]:30s} {size:24s} "
                       f"{usd(comp['monthly_usd'])}  {comp['source']}")
    for d in view["droplets"]:
        click.echo(f"{indent}  droplet {d['name'][:28]:28s} {(d.get('size') or '-'):24s}     {usd(d['monthly_usd'])}  "
                   f"{d['source']}")
    for db in view["databases"]:
        label = f"{db['database']} @ {db.get('cluster') or '?'}"
        click.echo(f"{indent}  database {label[:52]:52s} {usd(db['monthly_usd'])}  {db['source']}"
                   + (f"  ({db['note']})" if db.get("note") else ""))


def print_unassigned(data: dict) -> None:
    u = data.get("unassigned")
    if u is None:
        raise click.ClickException(
            "Only the account owner or an account-wide key (clients:read) may list what no client owns — a "
            "per-client key must not see the rest of the account.")
    click.echo(f"Not assigned to any client  —  {usd(u['monthly_usd']).strip()} USD/month\n")
    for app in u["apps"]:
        comps = ", ".join(c["name"] for c in app["components"])
        click.echo(f"  app      {app['name'][:32]:32s} {usd(app['monthly_usd'])}  [{comps}]")
    for d in u["droplets"]:
        click.echo(f"  droplet  {d['name'][:32]:32s} {usd(d['monthly_usd'])}  {d.get('size') or ''} {d.get('ip') or ''}")
    for c in u["clusters"]:
        names = ", ".join(c["unclaimed_databases"]) or "-"
        click.echo(f"  cluster  {c['cluster'][:32]:32s} {usd(c['monthly_usd'])}  of {usd(c['cluster_monthly_usd']).strip()}"
                   f" — unclaimed: {names}")
    click.echo("\nAssign one: operationsdo client <client> subapps <sub-app> assign app|database|droplet <name>")


def assign_body(kind: str, name: str, cluster: str | None, engine: str | None) -> dict:
    if kind == "app":
        return {"name": name, "kind": "app_platform"}
    if kind == "database":
        if not cluster:
            raise click.ClickException("assign database needs --cluster <cluster name>")
        return {"database_name": name, "cluster_name": cluster, "engine": engine or "pg"}
    return {"ip_address": name}


def run_scope(api, client_ref: str, words: tuple[str, ...], *, as_json: bool, refresh: bool,
              cluster: str | None, engine: str | None) -> None:
    """``api(method, path, payload=None)`` → data. ``words`` is everything after the client."""
    rows = api("GET", "/user/clients") or []
    client = resolve(rows, client_ref)
    words = list(words)

    def costs():
        if refresh:
            api("POST", f"/user/clients/{client['id']}/cloud-refresh", {})
            click.echo("Refresh queued: operations.do re-reads the DigitalOcean account in the background; "
                       "run again in a minute for the new numbers.", err=True)
        return api("GET", f"/user/clients/{client['id']}/costs")

    def out(data, printer):
        if as_json:
            click.echo(json.dumps(data, indent=2))
        else:
            printer(data)

    if not words:
        return out(costs(), print_summary)
    head, rest = words[0], words[1:]
    if head == "costs":
        def detail(data):
            print_summary(data)
            click.echo("")
            for view in data.get("clients") or []:
                if view["apps"] or view["droplets"] or view["databases"]:
                    print_subapp(view)
                    click.echo("")
        return out(costs(), detail)
    if head == "refresh":
        api("POST", f"/user/clients/{client['id']}/cloud-refresh", {})
        click.echo("Refresh queued: operations.do re-reads the DigitalOcean account (read-only at DigitalOcean).")
        return None
    if head == "unassigned":
        return out(costs(), print_unassigned)
    if head != "subapps":
        raise click.ClickException(f"Unknown: {head!r}. One of: health, costs, subapps, unassigned, refresh")

    if not rest or rest == ["list"]:
        data = costs()
        children = [v for v in data.get("clients") or [] if v.get("parent_id") == client["id"]]
        if as_json:
            return click.echo(json.dumps(children, indent=2))
        click.echo(f"{'SUB-APP':22s} {'APP PLATFORM':30s} {'TOTAL USD/mo':>13s}")
        for v in children:
            apps = ", ".join(a["name"] for a in v["apps"]) or ("none" if v["app_platform"] else "—")
            click.echo(f"{v['slug'][:22]:22s} {apps[:30]:30s} {usd(v['rollup']['total']):>13s}")
        return None

    sub = resolve(rows, rest[0], parent_id=client["id"])
    tail = rest[1:]
    if tail and tail[0] == "assign":
        if len(tail) != 3 or tail[1] not in ASSIGN_KINDS:
            raise click.ClickException("usage: … subapps <sub-app> assign app|database|droplet <name> [--cluster C]")
        kind, name = tail[1], tail[2]
        api("POST", f"/user/clients/{sub['id']}/resources/{ASSIGN_KINDS[kind]}", assign_body(kind, name, cluster, engine))
        click.echo(f"✓ {kind} {name} assigned to {sub['slug']} (recorded in operations.do; nothing changed at DigitalOcean)")
        return None

    view = subapp_view(costs(), sub["slug"])
    if not tail:
        return out(view, print_subapp)
    if tail[0] != "apps":
        raise click.ClickException(f"Unknown: {tail[0]!r}. One of: apps, assign")
    if len(tail) == 1:
        return out(view["apps"], lambda apps: [click.echo(f"{a['name']:34s} {usd(a['monthly_usd'])}  "
                                                          f"{len(a['components'])} component(s)") for a in apps]
                   or (None if apps else click.echo("No App Platform app.")))
    app = next((a for a in view["apps"] if tail[1] in (a["name"], a["id"])), None)
    if app is None:
        raise click.ClickException(f"{sub['slug']} owns no App Platform app {tail[1]!r}")

    def comps(a):
        click.echo(f"{a['name']}  —  {usd(a['monthly_usd']).strip()} USD/month")
        for c in a["components"]:
            size = f"{c.get('instance_size') or '-'}×{c.get('instance_count') or 1}"
            click.echo(f"  {(c.get('kind') or ''):8s} {c['name'][:30]:30s} {size:24s} {usd(c['monthly_usd'])}  "
                       f"{c['source']}  {c.get('run_command') or ''}")
    return out(app, comps)
