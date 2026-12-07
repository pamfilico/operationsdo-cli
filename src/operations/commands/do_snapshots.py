"""`operationsdo do snapshots` / `operationsdo do machines` — the recovery surface, from a terminal.

WHY THIS EXISTS. A snapshot is the only route to the data on a machine you can no longer log into.
No provider can inject an SSH key into a running instance, so a box whose key was lost is not
"hard to reach" — it is unreachable, permanently, with its disk intact and billing by the hour. The
way back is: image the disk, boot a clone with a key you DO hold, take the data off the clone.

That procedure was run by hand once, under pressure, to recover ~150k records from three machines.
These commands are that procedure, so the next time it is four commands and not an afternoon.

    operationsdo do machines list
    operationsdo do snapshots create --machine 604093442 --name rescue-mechanics
    operationsdo do snapshots restore 248310547 --name rescue-mechanics-clone --key-id 59825100
    operationsdo do snapshots delete 248310547          # ONLY after the data is verified elsewhere

Everything goes through operations.do, never the cloud provider directly — the CLI holds an operationsdo key
and no cloud credential at all. That is the difference from `operationsdo droplet`, which talks to the
provider with the account's own DigitalOcean token (doctl / environment) and so sees the whole fleet and can create: use that
one as the account operator, and this one wherever an app or a client key is the identity. Snapshots
live HERE because this is the path applications share, and recovery must work with the same
credential the application already has.
"""

import json
import os

import click

from operations.api_client import OpsApiClient

#: Match the SDK's defaults so a clone comes up the same way whichever tool booted it.
DEFAULT_REGION = "fra1"
DEFAULT_SIZE = "s-1vcpu-1gb"


def _client(ctx) -> OpsApiClient:
    """The environment's key first, then the rc's — as `spaces` does.

    `operationsdo admin token -- operationsdo do machines …` hands its temporary account key over in
    OPERATIONS_API_KEY; with no rc in the folder the config is None, and this used to crash on it.
    """
    config = (ctx.obj or {}).get("config") or {}
    api_key = (os.environ.get("OPERATIONS_API_KEY") or config.get("OPERATIONS_API_KEY") or "").strip()
    api_url = (os.environ.get("OPERATIONS_API_URL") or config.get("OPERATIONS_API_URL") or "").strip()
    if not api_key or not api_url:
        raise click.UsageError(
            "OPERATIONS_API_KEY and OPERATIONS_API_URL must be set (environment or .operationsdorc)")
    return OpsApiClient(api_url, api_key)


def _size_gb(snap: dict) -> float | None:
    """operations.do calls it `size_gb`; the provider calls it `size_gigabytes`.

    Read both. A client that knows only one of the names prints `?` for a real charge, which is how
    a forgotten 22G snapshot keeps billing with nothing on screen to suggest it.
    """
    for field in ("size_gb", "size_gigabytes"):
        value = snap.get(field)
        if value not in (None, ""):
            return float(value)
    return None


def _gb(snap: dict) -> str:
    size = _size_gb(snap)
    return f"{size:.1f}G" if size is not None else "?"


@click.group("do")
@click.pass_context
def do_group(ctx):
    """DigitalOcean resources: machines, snapshots, databases, redis, spaces, dns, apps, appspec."""
    pass


# ---- machines ---------------------------------------------------------------------------

@do_group.group("machines")
@click.pass_context
def machines_group(ctx):
    """The machines on the account."""
    pass


@machines_group.command("list")
@click.option("--tag", default=None, help="Only machines carrying this tag.")
@click.option("--json", "as_json", is_flag=True, help="Raw JSON instead of a table.")
@click.pass_context
def machines_list(ctx, tag, as_json):
    """List machines (id, name, status, ip)."""
    data = _client(ctx).sdk.machines.list(tag=tag or None)
    if as_json or not isinstance(data, list):
        click.echo(json.dumps(data, indent=2))
        return
    if not data:
        click.echo("no machines")
        return
    for m in data:
        click.echo(f"{str(m.get('id','?')):>12}  {str(m.get('name',''))[:34]:34s}  "
                   f"{str(m.get('status','')):9s}  {m.get('ip') or '-'}")
    click.echo(f"\n{len(data)} machine(s)")


@machines_group.command("get")
@click.argument("machine_id", type=int)
@click.pass_context
def machines_get(ctx, machine_id):
    """One machine, in full."""
    click.echo(json.dumps(_client(ctx).sdk.machines.get(machine_id), indent=2))


@machines_group.command("destroy")
@click.argument("machine_id", type=int)
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def machines_destroy(ctx, machine_id, yes):
    """Destroy a machine, and CHECK it is gone.

    The response carries `verified_gone`. A destroy that reports success and leaves the machine
    running is the one failure here that costs real money, quietly, by the hour.
    """
    if not yes:
        click.confirm(f"Destroy machine {machine_id}? This is irreversible.", abort=True)
    data = _client(ctx).sdk.machines.destroy(machine_id)
    click.echo(json.dumps(data, indent=2))
    if isinstance(data, dict) and data.get("verified_gone") is False:
        raise click.ClickException(
            f"machine {machine_id} was NOT verified gone — check it by hand, it may still bill")


# ---- snapshots --------------------------------------------------------------------------

@do_group.group("snapshots")
@click.pass_context
def snapshots_group(ctx):
    """Disk images: the way into a machine nobody can log into."""
    pass


@snapshots_group.command("list")
@click.option("--machine", "machine_id", default=None, type=int,
              help="Only snapshots taken from this machine.")
@click.option("--contains", default=None, help="Only snapshots whose name contains this.")
@click.option("--json", "as_json", is_flag=True, help="Raw JSON instead of a table.")
@click.pass_context
def snapshots_list(ctx, machine_id, contains, as_json):
    """List snapshots, with their size — which is what they bill for."""
    # The server filters by name itself; ask it to, rather than pulling the whole account down.
    data = _client(ctx).sdk.snapshots.list(name_contains=contains or None)
    snaps = data if isinstance(data, list) else []
    if machine_id is not None:
        snaps = [s for s in snaps if str(s.get("resource_id")) == str(machine_id)]
    if contains:  # belt and braces: an older backend without ?name_contains= returns everything
        snaps = [s for s in snaps if contains.lower() in str(s.get("name", "")).lower()]
    if as_json:
        click.echo(json.dumps(snaps, indent=2))
        return
    if not snaps:
        click.echo("no snapshots")
        return
    for s in snaps:
        click.echo(f"{str(s.get('id','?')):>12}  {str(s.get('name',''))[:40]:40s}  "
                   f"{_gb(s):>7}  {str(s.get('created_at',''))[:19]}")
    total = sum(_size_gb(s) or 0.0 for s in snaps)
    click.echo(f"\n{len(snaps)} snapshot(s), {total:.1f}G — billed until deleted")


@snapshots_group.command("get")
@click.argument("snapshot_id")
@click.pass_context
def snapshots_get(ctx, snapshot_id):
    """One snapshot, in full."""
    click.echo(json.dumps(_client(ctx).sdk.snapshots.get(snapshot_id), indent=2))


@snapshots_group.command("create")
@click.option("--machine", "machine_id", required=True, type=int, help="Machine to image.")
@click.option("--name", required=True,
              help="Name for the snapshot. MUST be unique on the account — it is the only handle "
                   "on the image until the provider finishes writing it.")
@click.pass_context
def snapshots_create(ctx, machine_id, name):
    """Image a machine's disk.

    Asynchronous, and the response carries an ACTION id, not a snapshot id — the provider's
    snapshot action never returns one. The image appears on the account minutes later, findable
    only by the name given here, which is why the name must be unique. Poll with

        operationsdo do snapshots list --contains <name>
    """
    data = _client(ctx).sdk.machines.act(machine_id, "snapshot", name=name)
    click.echo(json.dumps(data, indent=2))
    click.echo(f"\nimaging started. The snapshot id is NOT in that response — find it with:\n"
               f"  operationsdo do snapshots list --contains {name}")


@snapshots_group.command("restore")
@click.argument("snapshot_id")
@click.option("--name", required=True, help="Name for the new machine.")
@click.option("--key-id", "key_ids", multiple=True, type=int,
              help="SSH key id(s) to install — a key you ACTUALLY HOLD. Repeatable.")
@click.option("--size", default=DEFAULT_SIZE, show_default=True)
@click.option("--region", default=DEFAULT_REGION, show_default=True)
@click.option("--tag", "tags", multiple=True, help="Tag(s) for the new machine. Repeatable.")
@click.pass_context
def snapshots_restore(ctx, snapshot_id, name, key_ids, size, region, tags):
    """Boot a clone from a snapshot — the recovery itself.

    There is no special restore endpoint, because a snapshot id simply IS a bootable image. The
    clone carries the original's disk, so its data is readable with whatever key is installed HERE
    — which is the entire point: it fixes a lost key without the lost key.

    Pass `--key-id` for a key you hold. Omitting it boots a machine you cannot log into either,
    which repeats the original mistake at full price.
    """
    if not key_ids:
        click.confirm("No --key-id given: the clone will have NO key you hold and you will not be "
                      "able to log in. Continue anyway?", abort=True)
    data = _client(ctx).sdk.machines.create(name, image=str(snapshot_id), size=size, region=region,
                                            key_ids=list(key_ids) or None, tags=list(tags) or None)
    click.echo(json.dumps(data, indent=2))
    mid = data.get("id") if isinstance(data, dict) else None
    if mid:
        click.echo(f"\nbooting. It is NOT reachable yet — watch for an ip with:\n"
                   f"  operationsdo do machines get {mid}")


@snapshots_group.command("delete")
@click.argument("snapshot_id")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def snapshots_delete(ctx, snapshot_id, yes):
    """Delete a snapshot. Only once its data is verified somewhere else.

    Deleting is the right end of the lifecycle — a snapshot bills for its size forever otherwise —
    but it is also the irreversible one: this is the last copy of a disk whose machine is usually
    already destroyed.
    """
    if not yes:
        click.confirm(
            f"Delete snapshot {snapshot_id}? If its data is not already stored and VERIFIED "
            f"elsewhere, this destroys the only copy.", abort=True)
    click.echo(json.dumps(_client(ctx).sdk.snapshots.delete(snapshot_id), indent=2))
