"""Docker compose restart (down + up) on remote server."""

import click

from operations.compose_helpers import pubsub_worker_scale_flag
from operations.deploy_timing import phase as timing_phase

REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD", "DEPLOY_PATH"]


def run(ssh, config, registry=False, pull_images=True, **kwargs):
    """Stop containers then start them (with --build unless registry)."""
    deploy_path = config["DEPLOY_PATH"]
    compose_file = config.get("COMPOSE_FILE_REGISTRY" if registry else "COMPOSE_FILE",
                              "docker-compose.yml")
    env_file = config.get("ENV_FILE", ".env")

    base = f"cd {deploy_path} && docker compose --env-file {env_file} -f {compose_file}"
    scale = pubsub_worker_scale_flag(config)

    click.echo("Stopping containers...")
    with timing_phase("compose_down", category="ssh"):
        ssh.run(f"{base} down", stream=True)

    build_flag = "" if registry else "--build"
    pull_flag = "--pull always --quiet-pull" if registry and pull_images else ""   # --quiet-pull: see start.py
    click.echo("Starting containers...")
    if scale.strip():
        count = scale.rsplit("=", 1)[-1]
        click.echo(f"Pubsub workers: {count}")
    with timing_phase("compose_up", category="network", registry=registry):
        # Bound the up so a hung `--pull always` (slow registry / full disk) fails instead of wedging.
        up_timeout = int(config.get("COMPOSE_UP_TIMEOUT_SECONDS") or 900)
        up_cmd = f"{base} up {pull_flag} {build_flag} -d{scale}".replace(
            "docker compose", f"timeout {up_timeout} docker compose", 1)
        exit_code, _, _ = ssh.run(up_cmd, stream=True)

    if exit_code != 0:
        raise click.ClickException(f"docker compose up exited with status {exit_code}")
