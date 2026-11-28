"""Stream locally built Docker images to the droplet (no GitLab registry push)."""

import os
import subprocess
import tempfile

import click

from operations.deploy_timing import phase as timing_phase

REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD", "DEPLOY_PATH"]

DEFAULT_REGISTRY = "registry.gitlab.com/pamfilico/operationsdo"


def _registry_prefix(config: dict) -> str:
    repo_url = config.get("GITLAB_REPO_URL", "")
    if not repo_url:
        return DEFAULT_REGISTRY
    path = repo_url.split("://", 1)[-1].removesuffix(".git")
    return f"registry.{path}"


def run(ssh, config, service_build: dict, only: tuple[str, ...] = (), dry_run: bool = False) -> None:
    """docker save locally, SFTP to droplet, docker load on remote."""
    reg = _registry_prefix(config)
    all_services = list(service_build.keys())
    if only:
        unknown = [s for s in only if s not in service_build]
        if unknown:
            raise click.UsageError(
                f"Unknown service(s): {', '.join(unknown)}. "
                f"Available: {', '.join(all_services)}"
            )
    targets = list(only) if only else all_services

    with timing_phase("transfer_images_total", category="network"):
        for svc in targets:
            image = f"{reg}/{svc}:latest"
            remote_path = f"/tmp/ops-transfer-{svc}.tar"

            click.echo(f"\nTransferring {svc} (local tag: {image})...")
            with timing_phase(f"transfer_{svc}", category="network", service=svc, image=image):
                if dry_run:
                    click.echo(f"[dry-run] docker save {image} -> SFTP -> docker load")
                    continue

                with tempfile.NamedTemporaryFile(suffix=f"-{svc}.tar", delete=False) as tmp:
                    local_path = tmp.name

                try:
                    click.echo("  Saving image locally...")
                    subprocess.run(["docker", "save", "-o", local_path, image], check=True)
                    size_mb = os.path.getsize(local_path) / (1024 * 1024)
                    click.echo(f"  Archive: {size_mb:.1f} MB")
                    ssh.upload(local_path, remote_path, show_progress=True)

                    click.echo("  Loading on droplet...")
                    exit_code, _, _ = ssh.run(
                        f"docker load -i {remote_path} && rm -f {remote_path}",
                        stream=True,
                    )
                    if exit_code != 0:
                        raise click.ClickException(f"docker load failed for {svc} (exit {exit_code})")
                finally:
                    if os.path.exists(local_path):
                        os.unlink(local_path)

    click.echo(f"\nDone. Transferred: {', '.join(targets)}")
