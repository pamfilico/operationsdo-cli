"""Droplet commands via SDK endpoints."""

import json

import click

from operations.api_client import OpsApiClient


def _client(ctx) -> OpsApiClient:
    config = ctx.obj["config"]
    api_key = config.get("OPERATIONS_API_KEY", "")
    api_url = config.get("OPERATIONS_API_URL", "")
    if not api_key or not api_url:
        raise click.UsageError("OPERATIONS_API_KEY and OPERATIONS_API_URL must be set in .operationsdorc")
    return OpsApiClient(api_url, api_key)


@click.group("api-droplets")
@click.pass_context
def api_droplets_group(ctx):
    """Query droplets via the operations.do API."""
    pass


@api_droplets_group.command("list")
@click.pass_context
def list_droplets(ctx):
    """List all droplets."""
    data = _client(ctx).sdk.droplets.list()
    if isinstance(data, list):
        for d in data:
            click.echo(f"{d.get('id','?'):>12}  {d.get('name',''):30s}  {d.get('status','')}")
    else:
        click.echo(json.dumps(data, indent=2))


@api_droplets_group.command("get")
@click.option("--id", "droplet_id", required=True, type=int, help="Droplet ID.")
@click.pass_context
def get_droplet(ctx, droplet_id):
    """Get a single droplet by ID."""
    data = _client(ctx).sdk.droplets.get(droplet_id)
    click.echo(json.dumps(data, indent=2))


@api_droplets_group.command("action")
@click.option("--id", "droplet_id", required=True, type=int, help="Droplet ID.")
@click.option("--type", "action_type", required=True,
              type=click.Choice(["reboot", "power_on", "power_off", "shutdown", "power_cycle"]),
              help="Power action to perform.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def droplet_action(ctx, droplet_id, action_type, yes):
    """Perform a power action on a droplet (authenticated via the /sdk/droplets/<id>/action endpoint)."""
    if not yes:
        click.confirm(f"Run '{action_type}' on droplet {droplet_id}?", abort=True)
    data = _client(ctx).sdk.droplets.action(droplet_id, action_type)
    click.echo(json.dumps(data, indent=2))
