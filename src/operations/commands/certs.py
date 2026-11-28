"""Certificate inspection and search on remote server."""

import click

REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD"]

DEFAULT_CADDY_VOLUME = "caddy_data"


def run(ssh, config, **kwargs):
    """Inspect Caddy certificate directories."""
    volume = config.get("CADDY_DATA_VOLUME", DEFAULT_CADDY_VOLUME)

    # Resolve volume mountpoint dynamically
    ssh.run(f"echo '--- Resolving volume: {volume} ---'", stream=True)
    exit_code, output, _ = ssh.run(
        f"docker volume inspect {volume} --format '{{{{.Mountpoint}}}}' 2>/dev/null",
        stream=False,
    )
    base = output.strip() if exit_code == 0 and output.strip() else f"/var/lib/docker/volumes/{volume}/_data"

    commands = [
        ("Directory structure", f"ls -laR {base}"),
        ("ACME accounts", f"ls -la {base}/caddy/acme/ 2>/dev/null || echo 'No ACME directory'"),
        ("Production certs",
         f"find {base}/caddy/acme/acme-v02.api.letsencrypt.org-directory -type f 2>/dev/null | head -50 || echo 'No production certs'"),
        ("Staging certs",
         f"find {base}/caddy/acme/acme-staging-v02.api.letsencrypt.org-directory -type f 2>/dev/null | head -50 || echo 'No staging certs'"),
        ("Certificate files",
         f"find {base} -name '*.crt' -o -name '*.pem' -o -name '*.key' 2>/dev/null | head -20"),
    ]

    for desc, cmd in commands:
        click.echo(f"\n--- {desc} ---")
        ssh.run(cmd, stream=True)


def run_find(ssh, config, **kwargs):
    """Search for certificate files across the droplet."""
    searches = [
        ("Certificate files (.pem, .crt, .key)",
         "find /var/lib/docker /root -name '*.pem' -o -name '*.crt' -o -name '*.key' 2>/dev/null | head -20"),
        ("ACME directories",
         "find /var/lib/docker /root -type d -name 'acme' 2>/dev/null"),
        ("Caddy data directories",
         "find /var/lib/docker -type d -name 'caddy*' 2>/dev/null"),
        ("Docker volumes",
         "docker volume ls"),
    ]

    for desc, cmd in searches:
        click.echo(f"\n--- {desc} ---")
        ssh.run(cmd, stream=True)
