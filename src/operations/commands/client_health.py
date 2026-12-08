"""`operationsdo client <client> health …` — is it up right now, asked of operations.do.

    operationsdo client mysuite health                    its machines, a row per app
    operationsdo client shop health                       one app: addresses, containers, certificate
    operationsdo client shop health --saved               the last saved result, no check
    operationsdo client shop health incidents [--open]    past problems
    operationsdo client mysuite health watch --every 5 --no-email --weekly "mon 09:00" --to me@example.com
    operationsdo client mysuite health cleanup            which machines remove old image versions by themselves
    operationsdo client mysuite health cleanup box-1 --every 24 | --off | --now
    operationsdo client mysuite health restart box-1      DANGEROUS: takes every app on it offline

Exit code: 0 up, 1 a problem (or a to-do, with --strict). operations.do does the checking: this needs an API
key, no SSH key. `operationsdo health rc|droplet` is something else: is this repo's setup sound.
"""

from __future__ import annotations

import json
import re
import time
from datetime import datetime, timezone

import click

from operations.ops_api import Api

MARK = {"up": ("✓", "green"), "attention": ("!", "yellow"), "down": ("✗", "red"), "unknown": ("?", None)}
WORDS = {"up": "is up", "attention": "needs attention", "down": "is down", "unknown": "was not checked"}
DAYS = ("mon", "tue", "wed", "thu", "fri", "sat", "sun")
ACTIONS = ("incidents", "watch", "cleanup", "restart")
WAIT_SECONDS = 15 * 60


def mark(level: str) -> str:
    sign, colour = MARK.get(level, MARK["unknown"])
    return click.style(sign, fg=colour)


def span(seconds) -> str:
    if seconds is None:
        return "—"
    if seconds < 3600:
        return f"{max(1, int(seconds // 60))} min"
    return f"{int(seconds // 3600)} h" if seconds < 48 * 3600 else f"{int(seconds // 86400)} d"


def size(mb) -> str:
    return "—" if mb is None else f"{mb / 1024:.1f} GB" if mb >= 1000 else f"{mb} MB"


def when(iso: str | None) -> str:
    return datetime.fromisoformat(iso).astimezone().strftime("%d %b %H:%M") if iso else "never"


def count(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def meters(m: dict) -> str:
    if not m.get("cpu"):
        return "not checked yet" if m.get("reachable") is None else "can't look inside"
    docker = m["memory"].get("docker_mb")
    parts = [f"cpu {m['cpu']['percent']}%", f"memory {m['memory']['percent']}%" + (f" (docker {size(docker)})" if docker else ""),
             f"disk {m['disk']['percent']}%"]
    if m.get("edge"):
        parts.append(f"web server up {span(m['edge']['up_seconds'])}" if m["edge"]["running"] else "web server stopped")
    return "  ".join(parts)


def ok_addresses(app: dict) -> list[dict]:
    return [a for a in app["addresses"] if a["status"] and a["status"] < 400]


def app_row(app: dict) -> str:
    good, boxes, cert = ok_addresses(app), app.get("containers"), app.get("certificate")
    slowest = max((a["ms"] for a in good), default=None)
    ups = [c["up_seconds"] for c in (boxes or {}).get("items", []) if c["up_seconds"] is not None]
    cells = (f"{app['name'][:22]:22s}", f"{len(good)} of {len(app['addresses'])}" if app["addresses"] else "none",
             f"{slowest} ms" if slowest is not None else "—", f"{boxes['healthy']} of {boxes['total']}" if boxes else "—",
             size(boxes["memory_mb"]) if boxes else "—", span(min(ups)) if ups else "—",
             "—" if not cert else "ended" if cert["days_left"] is None or cert["days_left"] < 0 else f"{cert['days_left']} days")
    return "{} {:10s} {:8s} {:10s} {:8s} {:6s} {}".format(*cells)


def print_lists(result: dict, skip_problems: bool = False) -> None:
    for title, rows, level in (("problems", [] if skip_problems else result["problems"], None), ("to do", result["todo"], "attention")):
        if rows:
            click.echo(f"  {title}")
        for row in rows:
            click.echo(f"    {mark(level or row['level'])} {row['subject']}: {row['message']}")


def print_machines(result: dict) -> None:
    machines = result["machines"]
    apps = [a for m in machines for a in m["apps"]]
    hidden = sum(m["hidden_apps"] for m in machines)
    words = {"up": "everything is up", "attention": "something needs attention", "down": "something is down"}
    click.echo(f"{mark(result['level'])} {words.get(result['level'], 'not checked')} · {count(len(apps) + hidden, 'app')} "
               f"on {count(len(machines), 'machine')} · checked {when(result['checked_at'])}")
    for m in machines:
        click.echo(f"  {mark(m['level'])} {click.style(m['name'], bold=True)}  {m['ip']}   {meters(m)}")
        if m["apps"]:
            click.echo(f"      {'app':22s} {'addresses':10s} {'slowest':8s} {'containers':10s} {'memory':8s} {'up':6s} certificate")
        for app in m["apps"]:
            click.echo(f"    {mark(app['level'])} {app_row(app)}")
        if m["hidden_apps"]:
            click.echo(f"      and {count(m['hidden_apps'], 'app')} this key may not see")
    for app in result.get("elsewhere") or []:
        row = app_row(app) if "addresses" in app else app["name"]
        click.echo(f"  {mark(app['level'])} {row}   on no machine")
    print_lists(result)


def print_app(result: dict) -> None:
    app, m = result["app"], result.get("machine")
    where = f" · on {m['name']} ({meters(m)})" if m else ""
    if m and m.get("other_apps"):
        where += f", shared with {count(m['other_apps'], 'other app')}"
    click.echo(f"{mark(app['level'])} {app['name']} {WORDS[app['level']]}{where} · checked {when(app['checked_at'])}")
    for a in app["addresses"]:
        good = a["status"] and a["status"] < 400
        answer = a["status"] or (a["error"] or "—").replace("_", " ")
        click.echo(f"    {mark('up' if good else 'down' if a['status'] or a['error'] else 'unknown')} {answer}  "
                   f"{a['ms'] if a['ms'] is not None else '—':>5} ms  {a['url']}")
    boxes = app.get("containers")
    if boxes:
        click.echo(f"    {mark('up' if boxes['healthy'] == boxes['total'] else 'down')} containers   "
                   f"{boxes['healthy']} of {boxes['total']} healthy   memory {size(boxes['memory_mb'])}"
                   + (f" of {size(boxes['memory_limit_mb'])}" if boxes["memory_limit_mb"] else ""))
        for c in boxes["items"]:
            click.echo(f"        {mark(c['level'])} {c['name'][:34]:34s} {size(c['memory_mb']):8s} {c['note'] or 'up ' + span(c['up_seconds'])}")
    cert = app.get("certificate")
    if cert:
        ended = cert["days_left"] is None or cert["days_left"] < 0
        level = "down" if ended else "attention" if cert["days_left"] < 14 else "up"
        click.echo(f"    {mark(level)} certificate  " + ("ended" if ended else f"{cert['days_left']} days left ({cert['ends_at']})"))
    print_lists(result, skip_problems=app["level"] == "up")


def finish(ctx, result: dict, strict: bool) -> None:
    ctx.exit(0 if result["level"] == "up" and not (strict and result["todo"]) else 1)


def parse_weekly(text: str) -> dict:
    found = re.fullmatch(r"\s*([a-z]{3})[a-z]*\s+(\d{1,2}):(\d{2})\s*", text.lower())
    if not found or found[1] not in DAYS:
        raise click.BadParameter('say a day and a time, like "mon 09:00"', param_hint="--weekly")
    return {"weekly_email": True, "weekly_day": DAYS.index(found[1]), "weekly_time": f"{int(found[2]):02d}:{found[3]}"}


def print_watch(w: dict) -> None:
    if not w["enabled"]:
        by = w.get("covered_by")
        click.echo(f"{w['client']}: checked every {by['every_minutes']} minutes through {by['client'] or 'its machine'}"
                   if by else f"{w['client']}: not checked automatically")
        return
    click.echo(f"{w['client']}: checked every {w['every_minutes']} minutes")
    click.echo(f"  email when something goes down  {'on' if w['notify_email'] else 'off'}")
    weekly = f"on, {DAYS[w['weekly_day']]} {w['weekly_time']} ({w['timezone']})" if w["weekly_email"] else "off"
    click.echo(f"  weekly to-do email              {weekly}")
    click.echo(f"  sent to                         {w['email_to'] or '—'}")


def machines_in(result: dict) -> list[dict]:
    return [*(result.get("machines") or []), *([result["machine"]] if result.get("machine") else [])]


def cleanup_line(m: dict) -> str:
    c = m.get("cleanup") or {}
    last = c.get("last")
    often = {168: "every week", 24: "every day"}.get(c.get("every_hours"), f"every {c.get('every_hours')} hours")
    disk = f"disk {m['disk']['percent']}%" if m.get("disk") else "disk —"
    return (f"{m['name'][:26]:26s} {m['ip']:15s} {disk:9s} {often if c.get('enabled') else 'off':15s} "
            + (f"{last['message']} ({when(last['at'])})" if last else "never cleaned here"))


def register(group: click.Group, connect) -> None:
    """Add the hidden commands behind `client <client> health …`. ``connect(config, token, api_url)`` → ``Api``."""

    def command(name, *options):
        def wrap(fn):
            fn = click.pass_context(fn)
            for option in reversed((click.argument("client_ref"), *options,
                                    click.option("--token", default=None, help="operations.do API token."),
                                    click.option("--api-url", default=None, help="Override OPERATIONS_API_URL."))):
                fn = option(fn)
            return group.command(name, hidden=True)(fn)
        return wrap

    def health_of(ctx, token, api_url):
        api: Api = connect(ctx.obj.get("config") or {}, token, api_url)
        return api.sdk.clients.health

    as_json_option = click.option("--json", "as_json", is_flag=True)

    @command("health", as_json_option, click.option("--strict", is_flag=True, help="To-dos fail too."),
             click.option("--saved", is_flag=True, help="The last saved result, without a check."))
    def health(ctx, client_ref, as_json, strict, saved, token, api_url):
        """Is this client up? Exit 0 up, 1 a problem."""
        source = health_of(ctx, token, api_url)
        result = source.latest(client_ref) if saved else source.check(client_ref)
        if as_json:
            click.echo(json.dumps(result, indent=2))
        else:
            (print_app if result["view"] == "app" else print_machines)(result)
        finish(ctx, result, strict)

    @command("health-incidents", as_json_option, click.option("--open", "only_open", is_flag=True, help="Only those still open."),
             click.option("--limit", default=20, type=click.IntRange(1, 100)))
    def incidents(ctx, client_ref, as_json, only_open, limit, token, api_url):
        """Past problems, newest first."""
        rows = health_of(ctx, token, api_url).incidents(client_ref, open=only_open or None, limit=limit)
        if as_json:
            return click.echo(json.dumps(rows, indent=2))
        for r in rows["incidents"]:
            click.echo(f"{mark('up' if r['ended_at'] else r['level'])} {when(r['started_at'])} → "
                       f"{when(r['ended_at']) if r['ended_at'] else 'now':12s}  {r['subject']}: {r['message']}")
        if not rows["incidents"]:
            click.echo("No open problems." if only_open else "No problems recorded.")

    @command("health-watch", as_json_option,
             click.option("--every", type=click.Choice(["5", "10", "15", "30", "60"]), help="Minutes between checks."),
             click.option("--email/--no-email", default=None, help="Email when something goes down, and when it is back."),
             click.option("--weekly", default=None, help='The weekly to-do email: "mon 09:00".'),
             click.option("--no-weekly", is_flag=True), click.option("--timezone", "zone", default=None, help="For --weekly, e.g. Europe/Athens."),
             click.option("--to", default=None, help="The address for both emails."),
             click.option("--off", is_flag=True, help="Stop the automatic checks."))
    def watch(ctx, client_ref, as_json, every, email, weekly, no_weekly, zone, to, off, token, api_url):
        """Automatic checks. With no option: show them."""
        if weekly and no_weekly:
            raise click.UsageError("--weekly or --no-weekly, not both.")
        settings = parse_weekly(weekly) if weekly else {"weekly_email": False} if no_weekly else {}
        for name, value in (("every_minutes", int(every) if every else None), ("notify_email", email), ("timezone", zone), ("email_to", to)):
            if value is not None:
                settings[name] = value
        if off:
            if settings:
                raise click.UsageError("--off goes alone.")
            settings = {"enabled": False}
        result = health_of(ctx, token, api_url).watch(client_ref, **settings)
        click.echo(json.dumps(result, indent=2)) if as_json else print_watch(result)

    @command("health-cleanup", click.argument("machine", required=False),
             click.option("--every", type=click.Choice(["6", "12", "24", "168"]), help="Switch it on: hours between clean-ups."),
             click.option("--off", is_flag=True, help="Stop the automatic clean-up."),
             click.option("--now", is_flag=True, help="Clean once, now."))
    def cleanup(ctx, client_ref, machine, every, off, now, token, api_url):
        """Remove old image versions on the machines you pick. Keeps what runs and the version before; nothing stops."""
        if (every or off or now) and not machine:
            raise click.UsageError("Say which machine.")
        if sum(map(bool, (every, off, now))) > 1:
            raise click.UsageError("One of --every, --off, --now.")
        source = health_of(ctx, token, api_url)
        rows = [m for m in machines_in(source.latest(client_ref)) if machine in (None, m["name"], m["ip"])]
        if not rows:
            raise click.ClickException(f"{client_ref} has no machine {machine!r}." if machine else f"{client_ref} has no machines.")
        if every or off:
            settings = {"enabled": True, "every_hours": int(every)} if every else {"enabled": False}
            rows[0]["cleanup"] = source.cleanup(client_ref, machine=rows[0]["ip"], **settings)["cleanup"]
        if now:
            source.clean(client_ref, machine=rows[0]["ip"])
            click.echo("  cleaning…")
            started = time.monotonic()
            while time.monotonic() - started < WAIT_SECONDS:
                time.sleep(5)
                rows = [m for m in machines_in(source.latest(client_ref)) if m["ip"] == rows[0]["ip"]]
                last = rows[0]["cleanup"]["last"]
                if last["state"] != "running":
                    click.echo(f"{mark({'done': 'up', 'skipped': 'attention'}.get(last['state'], 'down'))} {last['message']}")
                    ctx.exit(0 if last["state"] == "done" else 1)
            raise click.ClickException("No answer about the clean-up after 15 minutes.")
        for m in rows:
            click.echo(cleanup_line(m))

    @command("health-restart", click.argument("machine"),
             click.option("--confirm", default=None, help="The machine's name, instead of typing it."))
    def restart(ctx, client_ref, machine, confirm, token, api_url):
        """DANGEROUS: restart a machine. Every app on it goes offline for a minute or two."""
        source = health_of(ctx, token, api_url)
        before = source.latest(client_ref)
        found = next((m for m in machines_in(before) if machine in (m["name"], m["ip"])), None)
        if found is None:
            raise click.ClickException(f"{client_ref} has no machine {machine!r}. "
                                       f"It has: {', '.join(m['name'] for m in machines_in(before)) or 'none'}")
        names = [a["name"] for a in found.get("apps") or ([before["app"]] if before.get("app") else [])]
        others = found.get("hidden_apps") or found.get("other_apps") or 0
        click.echo(f"This takes {count(len(names) + others, 'app')} offline for a minute or two:")
        click.echo("    " + " · ".join(names + ([f"{others} more"] if others else [])))
        typed = confirm if confirm is not None else click.prompt("Type the machine's name to restart it", default="", show_default=False)
        if typed != found["name"]:
            raise click.ClickException("That is not the machine's name. Nothing was restarted.")
        source.restart(client_ref, machine=found["ip"], confirm=typed)
        click.echo("  restarting…")
        started = time.monotonic()
        while time.monotonic() - started < WAIT_SECONDS:
            time.sleep(5)
            now = next((m for m in machines_in(source.latest(client_ref)) if m["ip"] == found["ip"]), {})
            info = now.get("restart") or {}
            if info.get("state") in ("done", "failed"):
                click.echo(f"{mark('up' if info['state'] == 'done' else 'down')} {info['message']}")
                ctx.exit(0 if info["state"] == "done" else 1)
        raise click.ClickException("No answer about the restart after 15 minutes. Check it: "
                                   f"operationsdo client {client_ref} health")
