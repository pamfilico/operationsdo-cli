"""``operationsdo client key`` — change the scopes of an EXISTING operations.do API key.

The key in an rc is also in that app's CI variable, so widening it by minting a new key means
rotating it in two places. These commands add or remove scopes on the key that is already there:

    operationsdo client key list                                     # names, prefixes, scopes
    operationsdo client key grant ci:musicapp client:musicapp:dns:storybook.music.example:write
    operationsdo client key revoke-scope ci:musicapp client:musicapp:dns:storybook.music.example:write
    operationsdo dns grant storybook.music.example --write              # the rc's OWN key, for DNS

KEY is the key's name (``ci:musicapp``), its prefix (``ops_1a2b3c4d``) or its id.

Who may do it — never an API key (a key must not widen itself):

* the account OWNER's dashboard session (``--session`` / ``OPERATIONS_SESSION_TOKEN``) →
  ``PATCH /sdk/api-keys/<key>`` on the rc's operations.do;
* otherwise the LOCAL operations.do on this machine (``http://localhost:7010``, its
  ``/internal/keys/scopes`` route — production answers 404 there), naming the owner with
  ``--owner`` / ``OPERATIONS_OWNER_EMAIL``. ``INTERNAL_API_SECRET`` is sent when set.

operations.do validates each scope (a DNS grant must be well-formed, a ``client:<slug>:…`` scope
must name one of the owner's clients), never leaves a key with no scopes, and audits the change.
"""

from __future__ import annotations

import json
import os

import click
from operationsdo_sdk import OperationsdoApiClient, OperationsError

from operations.ops_api import announce, api_base

LOCAL_URL = "http://localhost:7010"


def _session_token(config: dict, explicit: str | None) -> str | None:
    return (explicit or os.getenv("OPERATIONS_SESSION_TOKEN") or config.get("OPERATIONS_SESSION_TOKEN")
            or "").strip() or None


def _owner(config: dict, explicit: str | None) -> str:
    owner = (explicit or os.getenv("OPERATIONS_OWNER_EMAIL") or config.get("OPERATIONS_OWNER_EMAIL")
             or "").strip()
    if not owner:
        raise click.ClickException(
            "Without a dashboard session this goes through the LOCAL operations.do, which needs the "
            "account owner: pass --owner <email> (or set OPERATIONS_OWNER_EMAIL). Or pass --session "
            "<dashboard session token>."
        )
    return owner


def _error(exc: OperationsError, local: bool = False) -> click.ClickException:
    if exc.status_code is None:
        where = " — is the local operations.do running?" if local else ""
        return click.ClickException(f"Could not reach operations.do: {exc.message}{where}")
    hint = ""
    if local and exc.status_code == 404 and "No active API key" not in exc.message \
            and "no user" not in exc.message:
        hint = " — the local operations.do is older than /internal/keys/scopes; update it."
    return click.ClickException(f"operations.do ({exc.status_code}): {exc.message}{hint}")


def change_scopes(config: dict, key: str, *, add=(), remove=(), session: str | None = None,
                  owner: str | None = None, api_url: str | None = None) -> dict:
    """Add/remove scopes on ``key``; returns the key as operations.do now has it."""
    token = _session_token(config, session)
    local = not token
    try:
        if token:
            base = api_base(config, api_url).removesuffix("/api/v1")
            announce(base + "/api/v1")
            sdk = OperationsdoApiClient(base, token, retries=1)
            return sdk.api_keys.update_scopes(key, add=list(add), remove=list(remove))
        email = _owner(config, owner)
        base = (api_url or LOCAL_URL).rstrip("/").removesuffix("/api/v1")
        announce(base + "/api/v1")
        secret = (os.getenv("INTERNAL_API_SECRET") or "").strip()
        sdk = OperationsdoApiClient(base, secret or "local-operator", retries=1,
                                    auth_header="X-Ops-Internal-Secret")
        return sdk.api_keys.update_scopes_local(email, key, add=list(add), remove=list(remove))
    except OperationsError as exc:
        raise _error(exc, local) from None


def print_key(data: dict, as_json: bool) -> None:
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    changed = []
    if data.get("added"):
        changed.append("added " + ", ".join(data["added"]))
    if data.get("removed"):
        changed.append("removed " + ", ".join(data["removed"]))
    click.echo(click.style("✓ ", fg="green") + f"{data.get('name')} ({data.get('key_prefix')}): "
               + ("; ".join(changed) or "nothing to change"))
    for scope in data.get("scopes") or []:
        click.echo(f"    {scope}")


def _options(fn):
    fn = click.option("--json", "as_json", is_flag=True)(fn)
    fn = click.option("--api-url", "api_url", default=None,
                      help="operations.do to use (default: the rc's with --session, else the local one).")(fn)
    fn = click.option("--owner", default=None,
                      help="The account owner's email (local operations.do only).")(fn)
    fn = click.option("--session", default=None,
                      help="The owner's dashboard session token (else OPERATIONS_SESSION_TOKEN).")(fn)
    return fn


@click.group("key")
def key_group():
    """Change the scopes of an existing operations.do API key (owner only)."""


@key_group.command("grant")
@click.argument("key")
@click.argument("scopes", nargs=-1, required=True)
@_options
@click.pass_context
def key_grant(ctx, key, scopes, session, owner, api_url, as_json):
    """Add SCOPES to KEY (its name, prefix or id)."""
    config = ctx.obj.get("config") or {}
    if ctx.obj.get("dry_run"):
        return click.echo(f"would add to {key}: {', '.join(scopes)}")
    print_key(change_scopes(config, key, add=scopes, session=session, owner=owner, api_url=api_url), as_json)


@key_group.command("revoke-scope")
@click.argument("key")
@click.argument("scopes", nargs=-1, required=True)
@_options
@click.pass_context
def key_revoke_scope(ctx, key, scopes, session, owner, api_url, as_json):
    """Remove SCOPES from KEY. A key is never left with no scopes — revoke the key instead."""
    config = ctx.obj.get("config") or {}
    if ctx.obj.get("dry_run"):
        return click.echo(f"would remove from {key}: {', '.join(scopes)}")
    print_key(change_scopes(config, key, remove=scopes, session=session, owner=owner, api_url=api_url), as_json)


@key_group.command("list")
@click.option("--session", default=None, help="The owner's dashboard session token.")
@click.option("--api-url", "api_url", default=None)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def key_list(ctx, session, api_url, as_json):
    """The account's keys: name, prefix, scopes (needs the owner's session)."""
    config = ctx.obj.get("config") or {}
    token = _session_token(config, session)
    if not token:
        raise click.ClickException("Listing keys needs the owner's dashboard session: --session or "
                                   "OPERATIONS_SESSION_TOKEN.")
    base = api_base(config, api_url).removesuffix("/api/v1")
    try:
        keys = OperationsdoApiClient(base, token, retries=1).api_keys.list()
    except OperationsError as exc:
        raise _error(exc) from None
    if as_json:
        return click.echo(json.dumps(keys, indent=2))
    for k in keys:
        state = "" if k.get("is_active") else "  (revoked)"
        click.echo(f"{k.get('key_prefix')}  {k.get('name')}{state}")
        for scope in k.get("scopes") or []:
            click.echo(f"    {scope}")


def rc_key_prefix(config: dict) -> str:
    """The rc's own key, by its prefix (the first 12 characters — what operations.do shows)."""
    raw = (config.get("OPERATIONS_API_KEY") or "").strip()
    if not raw.startswith("ops_"):
        raise click.ClickException("The rc has no operations.do key (OPERATIONS_API_KEY=ops_…).")
    return raw[:12]
