"""API health check commands via SDK endpoints."""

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


@click.group("api-health")
@click.pass_context
def api_health_group(ctx):
    """Check API health and deployment status."""
    pass


@api_health_group.command("check")
@click.pass_context
def check(ctx):
    """Basic health check."""
    data = _client(ctx).sdk.status.health()
    click.echo(json.dumps(data, indent=2))


@api_health_group.command("deploy-status")
@click.pass_context
def deploy_status(ctx):
    """Detailed deployment status (DB, Redis, version)."""
    data = _client(ctx).sdk.status.deploy_status()
    click.echo(json.dumps(data, indent=2))
