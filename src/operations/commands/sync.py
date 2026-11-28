"""Git clone/update repository on remote server."""

import click

from operations import gitlab_access

REQUIRED_KEYS = [
    "DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD",
    "GITLAB_REPO_URL", "GITLAB_BRANCH", "DEPLOY_PATH",
]


def run(ssh, config, registry=False, keep_running=False, **kwargs):
    """Clone or update the repository on the droplet."""
    deploy_path = config["DEPLOY_PATH"]
    branch = config["GITLAB_BRANCH"]
    repo_url = config["GITLAB_REPO_URL"]
    # The rc's GITLAB_TOKEN, or the `droplet` deploy token operations.do mints (read-only,
    # rotated each deploy). None when the repo is public / there is no GitLab access.
    cred = (gitlab_access.machine_credential(config, "droplet")
            if gitlab_access.has_access(config) else None)
    auth_url = gitlab_access.git_url(repo_url, cred)
    env_file = config.get("ENV_FILE", ".env")
    compose_file = config.get("COMPOSE_FILE_REGISTRY" if registry else "COMPOSE_FILE",
                              "docker-compose.yml")

    # Check git
    exit_code, _, _ = ssh.run("command -v git", stream=False)
    if exit_code != 0:
        click.echo("Installing git...")
        ssh.run("apt update && apt install -y git", stream=True)

    # Check if repo exists
    exit_code, output, _ = ssh.run(
        f"[ -d '{deploy_path}/.git' ] && echo 'exists' || echo 'not-exists'",
        stream=False,
    )

    if "not-exists" in output or "exists" not in output:
        # Clone
        click.echo(f"Cloning {repo_url} -> {deploy_path}")
        ssh.run(f"rm -rf {deploy_path}", stream=False)
        exit_code, _, _ = ssh.run(f"git clone -b {branch} {auth_url} {deploy_path}", stream=True)
        if exit_code != 0:
            raise click.ClickException("Failed to clone repository")
    else:
        # Fetch + reset
        click.echo(f"Updating repository at {deploy_path}")
        if cred:
            # The credential baked into origin at clone time may have been rotated
            # since; point origin at the current one before fetching.
            ssh.run(f"cd {deploy_path} && git remote set-url origin '{auth_url}'", stream=False)
        ssh.run(f"cd {deploy_path} && git fetch --all", stream=True)
        exit_code, _, _ = ssh.run(
            f"cd {deploy_path} && git reset --hard origin/{branch}", stream=True
        )
        if exit_code != 0:
            raise click.ClickException(f"Failed to reset to origin/{branch}")
        ssh.run(f"cd {deploy_path} && git log -1 --oneline", stream=True)

    # Stop and remove containers after sync.
    #
    # keep_running=True is what a health-gated rollout passes. Tearing the stack
    # down here would defeat the whole mechanism twice over: the site would be
    # down before `up --wait` ever runs, and the containers a rollback falls back
    # to would already be destroyed. A rollout lets `compose up` recreate only
    # what actually changed.
    if keep_running:
        click.echo("Keeping containers running (rollout mode)")
    else:
        ssh.run(
            f"cd {deploy_path} && docker compose --env-file {env_file} -f {compose_file} down 2>/dev/null || true",
            stream=True,
        )
        # Sweep leftovers the compose file no longer knows about (renamed services,
        # a previous compose file's containers) — but NEVER the CI runner or the
        # job container it is executing this deploy from.
        #
        # This used to be a bare `docker ps -aq | xargs docker rm -f`, i.e. every
        # container on the host. That was survivable while CI ran on GitLab's
        # infrastructure. It is not survivable once `operationsdo runner` puts the runner
        # ON the droplet: the deploy deletes the runner and its own job container
        # mid-flight, dies before `compose up`, and leaves the stack down with no
        # CI left to fix it. Observed on adsapp 2026-08-26 — a full production
        # outage that needed a manual `compose up` to end.
        ssh.run(
            "docker ps -a --format '{{.ID}} {{.Names}}' "
            "| grep -viE '(^| )gitlab-runner|runner-.*-project-' "
            "| awk '{print $1}' "
            "| xargs -r docker rm -f 2>/dev/null || true",
            stream=True,
        )

    ssh.run(f"ls -lah {deploy_path}", stream=True)
