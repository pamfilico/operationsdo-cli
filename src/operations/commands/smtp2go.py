"""`operationsdo smtp2go` — SMTP2GO API keys held by operations.do, and what each one reaches.

    operationsdo smtp2go list                       every key: account, sub-accounts, domains, users
    operationsdo smtp2go add shop                add a key (read from a hidden prompt, or --key-stdin)
    operationsdo smtp2go show shop               the tree: accounts → domains, SMTP users, API keys
    operationsdo smtp2go domains                    every sender domain across keys, with DKIM / return path
    operationsdo smtp2go sync [shop]             re-read one key, or all of them
    operationsdo smtp2go rotate shop             a NEW key onto the same row (history kept)
    operationsdo smtp2go rename shop shop-prod
    operationsdo smtp2go deactivate|activate shop
    operationsdo smtp2go remove shop --yes       forget it in operations.do (SMTP2GO is not touched)

The key is checked against SMTP2GO, stored encrypted, and never printed again — only ``api-…8F2A``.
What a key reaches is discovered from SMTP2GO (its account, sub-accounts, their domains and users),
never from the label: the label is just a name for you. Read-only toward SMTP2GO for now.

Credential (an operations.do API key with ``smtp2go:read`` / ``smtp2go:write``, or an all-scope key):
``--token``, else ``$OPERATIONS_SMTP2GO_API_KEY``, else the rc's ``OPERATIONS_SMTP2GO_API_KEY``, else
``OPERATIONS_API_KEY`` (an app's client-scoped key is refused by operations.do: these are account-wide).
"""

from __future__ import annotations

import functools
import json
import os
import sys

import click

from operations.ops_api import api_for, seg

TOKEN_KEYS = ("OPERATIONS_SMTP2GO_API_KEY", "OPERATIONS_API_KEY")


def _credential(config: dict, token: str | None) -> str | None:
    if token:
        return token
    if os.environ.get("OPERATIONS_SMTP2GO_API_KEY"):
        return os.environ["OPERATIONS_SMTP2GO_API_KEY"]
    for key in TOKEN_KEYS:
        if (config.get(key) or "").strip():
            return config[key].strip()
    return None


def common(fn):
    """--token / --api-url / --json, resolved into ``api``."""
    @click.option("--token", default=None, help="operations.do API key with smtp2go scopes (overrides env/rc).")
    @click.option("--api-url", default=None, help="Override OPERATIONS_API_URL.")
    @click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
    @functools.wraps(fn)
    def wrapper(*args, token, api_url, as_json, **kwargs):
        config = dict((click.get_current_context().obj or {}).get("config") or {})
        if os.environ.get("OPERATIONS_API_URL") and not config.get("OPERATIONS_API_URL"):
            config["OPERATIONS_API_URL"] = os.environ["OPERATIONS_API_URL"]
        chosen = _credential(config, token)
        if not chosen:
            raise click.ClickException(
                "No operations.do credential. Create a key with smtp2go:read/smtp2go:write at operations.do → "
                "Settings → API keys, then pass --token or set OPERATIONS_SMTP2GO_API_KEY.")
        return fn(*args, api=api_for(config, chosen, api_url), as_json=as_json, **kwargs)
    return wrapper


def _dump(data) -> None:
    click.echo(json.dumps(data, indent=2, default=str))


def _resolve(api, ref: str) -> dict:
    """A key by id or by label (exact, then case-insensitive). Addressing only — never matching DNS."""
    keys = api.get("/smtp2go/keys") or []
    for row in keys:
        if row["id"] == ref or row["label"] == ref:
            return row
    folded = [row for row in keys if row["label"].lower() == ref.lower()]
    if len(folded) == 1:
        return folded[0]
    known = ", ".join(row["label"] for row in keys) or "none"
    raise click.ClickException(f"No SMTP2GO key {ref!r}. Known: {known}.")


def _read_key(key_stdin: bool, prompt: str) -> str:
    if key_stdin:
        value = sys.stdin.readline().strip()
    else:
        value = click.prompt(prompt, hide_input=True).strip()
    if not value:
        raise click.ClickException("No key given.")
    return value


def _tick(value) -> str:
    if value is True:
        return click.style("✓", fg="green")
    if value is False:
        return click.style("✗", fg="red")
    return "?"


def _summary_line(row: dict) -> str:
    state = "" if row.get("is_active") else click.style(" inactive", fg="yellow")
    error = click.style(" SYNC ERROR", fg="red") if row.get("last_error") else ""
    subs = f"{row['subaccounts']} sub-accounts · " if row.get("subaccounts") else ""
    cycle = row.get("cycle") or {}
    usage = f" · {cycle.get('used')}/{cycle.get('max')} this cycle" if cycle.get("max") is not None else ""
    return (f"{row['label'][:22]:22s} {row['key_hint']:12s} {subs}{len(row['domains'])} domains · "
            f"{row['smtp_users']} SMTP users · {row['api_keys']} API keys{usage}{state}{error}\n"
            f"{'':22s} {', '.join(row['domains']) or '-'}")


def _print_tree(detail: dict) -> None:
    click.echo(_summary_line(detail))
    caps = detail.get("capabilities") or {}
    if caps:
        click.echo("  can list: " + ", ".join(f"{name} {_tick(ok)}" for name, ok in sorted(caps.items())))
    if detail.get("last_error"):
        click.echo(click.style(f"  last sync error: {detail['last_error']}", fg="red"))
    for account in detail.get("accounts") or []:
        kind = "account" if account["kind"] == "account" else f"sub-account {account['external_id']}"
        cycle = account.get("cycle") or {}
        usage = f"  {cycle.get('used')}/{cycle.get('max')} emails" if cycle.get("max") is not None else ""
        click.echo(click.style(f"\n  {account.get('name') or account.get('email') or '-'}", bold=True)
                   + f"  ({kind}{', ' + account['status'] if account.get('status') else ''}){usage}")
        for held in account.get("held_keys") or []:
            click.echo(f"    own key  {held['label']} {held['key_hint']}  (added directly; SMTP2GO lists it here)")
        for domain in account.get("domains") or []:
            click.echo(f"    domain   {domain['fulldomain']:32s} DKIM {_tick(domain['dkim']['verified'])}  "
                       f"return-path {_tick(domain['return_path']['verified'])}  "
                       f"tracking {_tick(domain['tracking']['verified'])} {domain['tracking'].get('domain') or ''}")
        for user in account.get("smtp_users") or []:
            click.echo(f"    smtp     {user['username']:32s} {user.get('status') or '-'}"
                       f"{'' if user.get('sending_allowed') else click.style('  sending blocked', fg='yellow')}")
        for key in account.get("api_keys") or []:
            click.echo(f"    api key  {key['key_id']:32s} {key.get('status') or '-'}  {key.get('endpoints')} endpoints")


@click.group("smtp2go")
def smtp2go_group():
    """SMTP2GO keys held by operations.do: accounts, sub-accounts, domains, SMTP users (read-only)."""


@smtp2go_group.command("list")
@common
def list_cmd(api, as_json):
    """Every key and what it reaches."""
    rows = api.get("/smtp2go/keys") or []
    if as_json:
        return _dump(rows)
    if not rows:
        click.echo("No SMTP2GO keys yet. Add one: operationsdo smtp2go add <label>")
    # A sub-account's own key (SMTP2GO lists it on a master's sub-account) is printed under that master.
    nested: dict[str, list] = {}
    for row in rows:
        if row.get("nested_under"):
            nested.setdefault(row["nested_under"].get("master_key_id") or "", []).append(row)
    for row in rows:
        if row.get("nested_under"):
            continue
        click.echo(_summary_line(row))
        for child in nested.get(row["id"], []):
            under = child["nested_under"].get("account_name") or child["nested_under"].get("subaccount_id")
            click.echo(f"  ↳ {child['label']} {child['key_hint']}  — own key of sub-account {under}")


@smtp2go_group.command("add")
@click.argument("label")
@click.option("--key-stdin", is_flag=True, help="Read the SMTP2GO key from stdin (else a hidden prompt).")
@common
def add_cmd(api, as_json, label, key_stdin):
    """Add an SMTP2GO API key under LABEL (just a name for you); it is checked, encrypted and read at once."""
    detail = api.post("/smtp2go/keys", {"label": label, "api_key": _read_key(key_stdin, "SMTP2GO API key")})
    if as_json:
        return _dump(detail)
    click.echo(click.style(f"Added {detail['label']} ({detail['key_hint']}).", fg="green"))
    _print_tree(detail)


@smtp2go_group.command("show")
@click.argument("key")
@common
def show_cmd(api, as_json, key):
    """KEY (label or id): its accounts → sender domains, SMTP users, API keys."""
    detail = api.get(f"/smtp2go/keys/{seg(_resolve(api, key)['id'])}")
    if as_json:
        return _dump(detail)
    _print_tree(detail)


@smtp2go_group.command("domains")
@common
def domains_cmd(api, as_json):
    """Every sender domain across every key, with its DKIM / return-path / tracking state."""
    rows = api.get("/smtp2go/domains") or []
    if as_json:
        return _dump(rows)
    for row in rows:
        where = row["account"].get("name") or "-"
        click.echo(f"{row['fulldomain']:32s} DKIM {_tick(row['dkim']['verified'])}  return-path "
                   f"{_tick(row['return_path']['verified'])}  tracking {_tick(row['tracking']['verified'])}   "
                   f"{row['account']['kind']} {where} · key {row['key']['label']}")


@smtp2go_group.command("sync")
@click.argument("key", required=False)
@common
def sync_cmd(api, as_json, key):
    """Re-read KEY from SMTP2GO, or every active key."""
    if key:
        result = api.post(f"/smtp2go/keys/{seg(_resolve(api, key)['id'])}/sync")
        if as_json:
            return _dump(result)
        return _print_tree(result)
    results = api.post("/smtp2go/sync") or []
    if as_json:
        return _dump(results)
    for item in results:
        status = click.style("ok", fg="green") if item.get("ok") else click.style(item.get("error") or "failed", fg="red")
        click.echo(f"{item['label']:22s} {status}  {item.get('subaccounts', 0)} sub-accounts · "
                   f"{item.get('domains', 0)} domains · {item.get('smtp_users', 0)} SMTP users")


@smtp2go_group.command("rotate")
@click.argument("key")
@click.option("--key-stdin", is_flag=True, help="Read the NEW SMTP2GO key from stdin (else a hidden prompt).")
@common
def rotate_cmd(api, as_json, key, key_stdin):
    """Put a NEW SMTP2GO key onto KEY's row: same accounts, domains and users, re-read with the new key.

    Create the new key in SMTP2GO first; delete the old one there afterwards.
    """
    row = _resolve(api, key)
    detail = api.call("PATCH", f"/smtp2go/keys/{seg(row['id'])}",
                      body={"api_key": _read_key(key_stdin, f"NEW SMTP2GO key for {row['label']}")})
    if as_json:
        return _dump(detail)
    click.echo(click.style(f"Rotated {row['label']}: {row['key_hint']} → {detail['key_hint']}.", fg="green"))
    click.echo("Now delete the old key in SMTP2GO (Sending → API Keys).")


@smtp2go_group.command("rename")
@click.argument("key")
@click.argument("new_label")
@common
def rename_cmd(api, as_json, key, new_label):
    """Give KEY a new label."""
    detail = api.call("PATCH", f"/smtp2go/keys/{seg(_resolve(api, key)['id'])}", body={"label": new_label})
    if as_json:
        return _dump(detail)
    click.echo(f"Renamed to {detail['label']}.")


def _set_active(api, key: str, active: bool, as_json: bool) -> None:
    detail = api.call("PATCH", f"/smtp2go/keys/{seg(_resolve(api, key)['id'])}", body={"is_active": active})
    if as_json:
        return _dump(detail)
    click.echo(f"{detail['label']} is now {'active' if active else 'inactive (kept, not synced by `sync`)'}.")


@smtp2go_group.command("deactivate")
@click.argument("key")
@common
def deactivate_cmd(api, as_json, key):
    """Keep KEY but leave it out of `sync` (all)."""
    _set_active(api, key, False, as_json)


@smtp2go_group.command("activate")
@click.argument("key")
@common
def activate_cmd(api, as_json, key):
    """Put KEY back into `sync` (all)."""
    _set_active(api, key, True, as_json)


@smtp2go_group.command("remove")
@click.argument("key")
@click.option("--yes", is_flag=True, help="Do not ask.")
@common
def remove_cmd(api, as_json, key, yes):
    """Forget KEY and its inventory in operations.do. SMTP2GO itself is not touched."""
    row = _resolve(api, key)
    if not yes:
        click.confirm(f"Forget {row['label']} ({row['key_hint']}) and everything read through it?", abort=True)
    result = api.delete(f"/smtp2go/keys/{seg(row['id'])}")
    if as_json:
        return _dump(result)
    click.echo(f"Forgot {row['label']}. The key still works in SMTP2GO until you delete it there.")
