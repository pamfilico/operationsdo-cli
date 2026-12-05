"""Docker cleanup on remote server."""

import click

from operations import tenancy

REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD"]


def run(ssh, config, registry_mode=False, **kwargs):
    """Remove Docker resources on the droplet.

    Registry deploys use light cleanup so pulled images stay cached between runs.
    """
    shared = tenancy.is_shared(ssh, config)
    if shared and not registry_mode:
        tenancy.refuse_host_owned("cleanup", config, ssh)
    if registry_mode:
        click.echo("Light cleanup (registry mode — keeping pulled images)...")
        deploy_path = config.get("DEPLOY_PATH", "")
        compose_file = config.get("COMPOSE_FILE_REGISTRY", "docker-compose.yml")
        env_file = config.get("ENV_FILE", ".env")
        if deploy_path:
            ssh.run(
                f"cd {deploy_path} && docker compose --env-file {env_file} -f {compose_file} down 2>/dev/null || true",
                stream=True,
            )
        if not shared:   # dangling images may be a neighbour's mid-deploy
            ssh.run("docker image prune -f", stream=True)
        ssh.run("docker system df", stream=True)
        return

    ssh.run("docker system df", stream=True)

    steps = [
        ("Stopping all containers",
         "docker stop $(docker ps -aq) 2>/dev/null || echo 'No running containers'"),
        ("Removing all containers",
         "docker rm -f $(docker ps -aq) 2>/dev/null || echo 'No containers to remove'"),
        ("Removing all images",
         "docker rmi -f $(docker images -aq) 2>/dev/null || echo 'No images to remove'"),
        ("Removing volumes (preserving Caddy SSL certs)",
         "docker volume ls -q | grep -v 'caddy_data' | grep -v 'caddy_config' | xargs -r docker volume rm 2>/dev/null || echo 'No volumes to remove'"),
        ("Pruning networks",
         "docker network prune -f"),
        ("System prune",
         "docker system prune -af"),
    ]

    for desc, cmd in steps:
        ssh.run(f"echo '--- {desc} ---' && {cmd}", stream=True)

    ssh.run("df -h", stream=True)
    ssh.run("docker system df", stream=True)
