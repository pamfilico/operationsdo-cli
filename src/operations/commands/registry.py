"""GitLab container registry login on remote server."""

import shlex

import click

from operations import gitlab_access

#: GitLab access comes from gitlab_access: the rc's GITLAB_TOKEN, or a `droplet` deploy
#: token (read_registry + read_repository) that operations.do mints and rotates.
REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD"]


def run(ssh, config, **kwargs):
    """Login to registry.gitlab.com on the droplet."""
    cred = gitlab_access.machine_credential(config, "droplet")
    user = cred.username or config.get("GITLAB_REGISTRY_USER", "pamfilico")

    # Check docker
    exit_code, _, _ = ssh.run("command -v docker", stream=False)
    if exit_code != 0:
        raise click.ClickException("Docker is not installed on the droplet")

    how = "operations.do deploy token" if cred.via_ops else "rc GITLAB_TOKEN"
    click.echo(f"Logging into registry.gitlab.com as {user} ({how})...")
    exit_code, _, _ = ssh.run(
        f"printf '%s' {shlex.quote(cred.password)} | docker login registry.gitlab.com "
        f"-u {shlex.quote(user)} --password-stdin",
        stream=True,
    )

    if exit_code != 0:
        raise click.ClickException("Failed to login to GitLab Container Registry")

    click.echo("Registry login successful")
