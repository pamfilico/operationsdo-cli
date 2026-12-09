"""`operationsdo app <client> <subapp> spaces …` — an app's own Spaces bucket, through operations.do.

    operationsdo app tradesapp tradesapp-core spaces create tradesapp-core-assets \\
        --prefix users/ --prefix app/ --suffix CORE
    operationsdo app tradesapp tradesapp-core spaces list
    operationsdo app tradesapp tradesapp-core spaces key-delete DO00…

Unlike `operationsdo do spaces` (which signs DigitalOcean calls with a DO token on this machine), these ask
operations.do, which holds the token and never returns it. The app's own client-scoped key
(`OPERATIONS_API_KEY`, `client:<slug>:write`) is all the rc needs, and operations.do only lets it
touch buckets named after the client (`<slug>`, `<slug>-…` or `<slug>spaces`) — for a sub-app, also
after its suite (`operationsdo app agora agora-core spaces create agoraspaces`).

The secret comes back ONCE. `create` writes it straight into the rc (``SPACES_*`` in the section
given by --rc-section, ``[DEFAULT]`` by default) and prints everything else — never the secret,
unless --show-secret.
"""

from __future__ import annotations

import json

import click

from operations.api_client import OpsApiClient
from operations.commands.digitalocean import Target, TARGET_SECTIONS, build_target, digitalocean_group
from operations.commands.setup_key import _upsert_rc_section

REGIONS = ("nyc3", "ams3", "sfo3", "sgp1", "fra1", "syd1", "blr1", "tor1")


@digitalocean_group.group("spaces")
def spaces_group():
    """The app's own Spaces bucket and the one key scoped to it (via operations.do)."""


def spaces_command(name):
    """A `spaces` subcommand with --prod/--dev/--local (which rc section's operations.do key to use)
    and --api-url (e.g. a local operations.do, http://localhost:7010)."""

    def decorator(fn):
        @spaces_group.command(name, help=fn.__doc__)
        @click.option("--prod", "target_name", flag_value="prod", default=True,
                      help="Use the [production] section's OPERATIONS_API_KEY (default).")
        @click.option("--dev", "target_name", flag_value="dev",
                      help="Use the [development] section's.")
        @click.option("--local", "target_name", flag_value="local",
                      help="Use the [local] section's.")
        @click.option("--api-url", default=None, help="Override OPERATIONS_API_URL.")
        @click.pass_context
        def wrapper(ctx, target_name, api_url, **options):
            target = build_target(ctx, target_name)
            return fn(target, _api(target, api_url), **options)

        wrapper.params.extend(getattr(fn, "__click_params__", []))
        return wrapper

    return decorator


def _api(target: Target, api_url: str | None) -> OpsApiClient:
    key = (target.config.get("OPERATIONS_API_KEY") or "").strip()
    url = (api_url or target.config.get("OPERATIONS_API_URL") or "").strip()
    if not key or not url:
        raise click.ClickException(
            f"[{TARGET_SECTIONS[target.name]}] of {target.rc_path} needs OPERATIONS_API_KEY and "
            f"OPERATIONS_API_URL (or pass --api-url).")
    if "localhost" in url or "127.0.0.1" in url:
        click.echo(f"target: {url}  ← LOCAL operations.do", err=True)
    return OpsApiClient(url, key)


def _client_ref(target: Target) -> str:
    """What operations.do knows the sub-app as: its OPERATIONS_CLIENT_ID, else the slug given."""
    return (target.config.get("OPERATIONS_CLIENT_ID") or "").strip() or target.subapp


@spaces_command("list")
@click.option("--json", "as_json", is_flag=True)
def spaces_list(target: Target, api: OpsApiClient, as_json):
    """The app's buckets and the keys that reach them (never a secret)."""
    data = api.sdk.do.spaces.buckets(client=_client_ref(target))
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    for name in data.get("leftover_temp_keys") or []:
        click.echo(click.style(f"!  leftover full-access temp key {name} — revoke it", fg="red"))
    if not data["keys"]:
        click.echo(f"{data['client']}: no Spaces keys.")
        return
    click.echo(f"{'KEY NAME':32s}  {'ACCESS KEY':24s}  GRANTS")
    for k in data["keys"]:
        grants = ", ".join(f"{g['bucket']}:{g['permission']}" for g in k["grants"])
        click.echo(f"{k['name']:32s}  {k['access_key']:24s}  {grants}")


@spaces_command("create")
@click.argument("bucket", required=False)
@click.option("--region", default="fra1", show_default=True, type=click.Choice(REGIONS))
@click.option("--prefix", "prefixes", multiple=True,
              help="Folder marker to create, e.g. --prefix users/ --prefix app/. Repeatable.")
@click.option("--permission", default="readwrite", show_default=True,
              type=click.Choice(["read", "readwrite"]))
@click.option("--key-name", default=None, help="Default: <bucket>-key.")
@click.option("--replace", is_flag=True,
              help="The bucket already has a key: mint a new one, then revoke the old.")
@click.option("--rc-section", default="DEFAULT", show_default=True,
              help="Where the SPACES_* values are written in the rc.")
@click.option("--suffix", default="", help="Append _<SUFFIX> to each name (SPACES_BUCKET_CORE).")
@click.option("--no-write-rc", is_flag=True, help="Do not write the rc (then the secret is lost "
              "unless --show-secret).")
@click.option("--show-secret", is_flag=True, help="Also print the secret key.")
@click.option("--yes", is_flag=True, help="Skip the confirmation (a Space bills monthly).")
def spaces_create(target: Target, api: OpsApiClient, bucket, region, prefixes, permission,
                  key_name, replace, rc_section, suffix, no_write_rc, show_secret, yes):
    """Create the app's bucket (default: named after the sub-app) and its ONE scoped key."""
    name = bucket or target.subapp
    if not yes:
        click.echo(f"Create Spaces bucket {name!r} in {region} with a {permission} key scoped to it "
                   f"(via operations.do). A Space carries a flat monthly charge.")
        click.confirm("Proceed?", abort=True)
    data = api.sdk.do.spaces.create_bucket(client=_client_ref(target), body={
        "bucket": name, "region": region, "prefixes": list(prefixes), "permission": permission,
        "key_name": key_name, "replace_keys": replace,
    })
    end = f"_{suffix.upper()}" if suffix else ""
    values = {
        f"SPACES_BUCKET{end}": data["bucket"],
        f"SPACES_REGION{end}": data["region"],
        f"SPACES_ENDPOINT{end}": data["endpoint"],
        f"SPACES_ACCESS_KEY{end}": data["access_key"],
        f"SPACES_SECRET_KEY{end}": data["secret_key"],
    }
    if not no_write_rc:
        _upsert_rc_section(target.rc_path, rc_section, values)
    click.echo(f"bucket     {data['bucket']} ({data['region']}, "
               f"{'created' if data['created'] else 'already there'})")
    click.echo(f"url        {data['url']}")
    click.echo(f"prefixes   {', '.join(data['prefixes']) or '-'}")
    click.echo(f"key        {data['key_name']}  {data['access_key']}  ({data['permission']}, "
               f"this bucket only)")
    iso = data.get("isolation") or {}
    others = "; ".join(f"{b} → {c}" for b, c in (iso.get("other_buckets") or {}).items())
    click.echo(f"isolation  ListBuckets → {iso.get('list_buckets')}" + (f"; {others}" if others else ""))
    if data.get("revoked"):
        click.echo(f"revoked    {', '.join(data['revoked'])}")
    if not no_write_rc:
        click.echo(f"rc         [{rc_section}] {', '.join(values)} → {target.rc_path}")
    if show_secret:
        click.echo(f"secret     {data['secret_key']}")


@spaces_command("key-delete")
@click.argument("access_key")
@click.option("--yes", is_flag=True)
def spaces_key_delete(target: Target, api: OpsApiClient, access_key, yes):
    """Revoke one of the app's Spaces keys (anything using it stops at once)."""
    if not yes:
        click.confirm(f"Revoke {access_key}?", abort=True)
    api.sdk.do.spaces.delete_key(access_key, client=_client_ref(target))
    click.echo(f"revoked {access_key}")
