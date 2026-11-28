"""Full deployment orchestrator."""

import click

from operations.commands import cleanup, sync, upload_env, registry, restart, rollout
from operations.deploy_timing import phase as timing_phase

REQUIRED_KEYS = [
    "DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD",
    "GITLAB_REPO_URL", "GITLAB_BRANCH", "DEPLOY_PATH",
]


def run(ssh, config, registry_mode=False, pull_images=True,
        rollout_mode=False, tag="latest", wait_timeout=rollout.DEFAULT_WAIT_TIMEOUT,
        **kwargs):
    """Run the full deployment pipeline.

    Default:  cleanup -> sync -> upload-env -> [registry-login] -> restart
    Rollout:  sync -> upload-env -> [registry-login] -> health-gated rollout

    ``rollout_mode`` deliberately SKIPS the cleanup step. Cleanup's first action
    is ``docker compose down``, which is precisely the outage a rollout exists to
    avoid — and tearing the stack down would also destroy the running containers
    that a rollback needs to fall back to.
    """
    with timing_phase("deploy_total", category="deploy"):
        if rollout_mode:
            click.echo("Step 1: Cleanup SKIPPED (rollout keeps the stack up)")
        else:
            click.echo("Step 1: Cleaning up Docker resources...")
            with timing_phase("deploy_cleanup", category="ssh"):
                cleanup.run(ssh, config, registry_mode=registry_mode)

        click.echo("\nStep 2: Syncing repository...")
        with timing_phase("deploy_sync", category="network"):
            sync.run(ssh, config, registry=registry_mode, keep_running=rollout_mode)

        click.echo("\nStep 3: Uploading environment file...")
        with timing_phase("deploy_upload_env", category="ssh"):
            upload_env.run(ssh, config)

        if registry_mode and pull_images:
            click.echo("\nStep 3.5: Logging into GitLab Container Registry...")
            with timing_phase("deploy_registry_login", category="network"):
                registry.run(ssh, config)
        elif registry_mode:
            click.echo("\nStep 3.5: Registry login skipped (images loaded directly)")

        if rollout_mode:
            click.echo("\nStep 4: Health-gated rollout...")
            rollout.run(
                ssh, config,
                tag=tag,
                registry=registry_mode,
                wait_timeout=wait_timeout,
            )
        else:
            click.echo("\nStep 4: Restarting server...")
            with timing_phase("deploy_restart", category="network"):
                restart.run(ssh, config, registry=registry_mode, pull_images=pull_images)

    click.echo("\nDeployment complete")
