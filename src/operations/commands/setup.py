"""Install Docker Engine + the compose plugin on a fresh droplet.

DISTRO-AWARE. Docker publishes separate apt repositories per distribution, and
the suite name is the distribution's codename — ``noble`` for Ubuntu 24.04,
``trixie`` for Debian 13. Hardcoding either one makes this command fail on the
other with an opaque 404 from ``apt update``, several steps after the real
mistake. So the repository is derived from the droplet's own ``/etc/os-release``
and then CHECKED against download.docker.com before it is written.

The distro can be pinned in the rc when detection is not what you want:

    [production]
    DROPLET_OS = debian          # debian | ubuntu
    DROPLET_OS_CODENAME = trixie # only needed when the codename is unusable

Both are local-only keys: they describe the host, not the app, and are never
uploaded to the droplet's env file.
"""

import click

REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD"]

#: Distributions Docker ships an apt repository for and this command supports.
SUPPORTED_DISTROS = ("debian", "ubuntu")

#: Unchanged from the original single-distro implementation ON PURPOSE. Docker's
#: current docs use /etc/apt/keyrings/docker.asc, but every droplet in the fleet
#: was set up with this path; moving it would leave a stale keyring plus a second
#: source list behind and make re-running `setup` non-idempotent.
KEYRING = "/usr/share/keyrings/docker-archive-keyring.gpg"


def resolve_distro(ssh, config) -> tuple[str, str]:
    """Return ``(distro_id, codename)`` for the droplet's Docker repository.

    The rc wins over detection; detection reads ``/etc/os-release`` rather than
    ``lsb_release``, which a minimal Debian image does not install.
    """
    distro = (config.get("DROPLET_OS") or "").strip().lower()
    codename = (config.get("DROPLET_OS_CODENAME") or "").strip().lower()
    if distro and codename:
        click.echo(f"Distro pinned by the rc: {distro} {codename}")
        return distro, codename

    exit_code, out, _ = ssh.run(
        '. /etc/os-release 2>/dev/null && printf "%s|%s|%s" '
        '"$ID" "$VERSION_CODENAME" "$ID_LIKE"',
        stream=False,
    )
    # get_pty=True means the output can carry carriage returns.
    parts = (out or "").replace("\r", "").strip().split("|")
    detected_id = parts[0].strip().lower() if len(parts) > 0 else ""
    detected_codename = parts[1].strip().lower() if len(parts) > 1 else ""
    id_like = parts[2].strip().lower().split() if len(parts) > 2 else []

    if exit_code != 0 or not detected_id:
        raise click.ClickException(
            "Could not read /etc/os-release on the droplet. Pin the distro in the "
            "rc instead:\n    DROPLET_OS = debian\n    DROPLET_OS_CODENAME = trixie"
        )

    distro = distro or detected_id
    codename = codename or detected_codename

    if distro not in SUPPORTED_DISTROS:
        # Derivatives (Raspbian, Mint, Pop!_OS) declare their base in ID_LIKE and
        # can use the base's repository — but their codename usually cannot, so say
        # so plainly rather than writing a source list that 404s.
        base = next((c for c in id_like if c in SUPPORTED_DISTROS), None)
        if not base:
            raise click.ClickException(
                f"Unsupported distribution '{distro}'. Docker repositories are "
                f"available for: {', '.join(SUPPORTED_DISTROS)}. Pin DROPLET_OS "
                f"and DROPLET_OS_CODENAME in the rc to override."
            )
        click.echo(
            f"'{distro}' is {base}-based; using the {base} repository. "
            f"Set DROPLET_OS_CODENAME if '{codename}' is not a {base} codename."
        )
        distro = base

    if not codename:
        raise click.ClickException(
            f"/etc/os-release on the droplet has no VERSION_CODENAME (distro "
            f"'{distro}'). Set DROPLET_OS_CODENAME in the rc."
        )

    click.echo(f"Detected {detected_id} ({codename}) -> docker repo: {distro}/{codename}")
    return distro, codename


def run(ssh, config, **kwargs):
    """Install Docker Engine, the compose plugin and buildx on the droplet."""
    distro, codename = resolve_distro(ssh, config)
    repo_url = f"https://download.docker.com/linux/{distro}"

    steps = [
        ("Updating system packages",
         "apt-get update -qq"),
        # gnupg is what provides `gpg --dearmor` below. Ubuntu's cloud images ship
        # it; a minimal Debian image does NOT, and without it the keyring step
        # fails with "gpg: command not found".
        ("Installing dependencies",
         "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
         "apt-transport-https ca-certificates curl gnupg"),
        # Fail HERE, with the URL in the message, rather than at `apt update` with
        # a bare 404 that says nothing about which suite was wrong.
        ("Checking Docker publishes this suite",
         f"curl -fsS -o /dev/null {repo_url}/dists/{codename}/Release || "
         f"{{ echo 'no Docker repository at {repo_url}/dists/{codename}'; "
         f"echo 'pin DROPLET_OS / DROPLET_OS_CODENAME in the rc'; exit 1; }}"),
        ("Adding Docker GPG key",
         f"install -m 0755 -d $(dirname {KEYRING}) && "
         f"curl -fsSL {repo_url}/gpg | gpg --batch --yes --dearmor -o {KEYRING} && "
         f"chmod a+r {KEYRING}"),
        ("Adding Docker repository",
         f'echo "deb [arch=$(dpkg --print-architecture) signed-by={KEYRING}] '
         f'{repo_url} {codename} stable" > /etc/apt/sources.list.d/docker.list'),
        ("Updating package index",
         "apt-get update -qq"),
        # docker-compose-plugin is NOT optional: operationsdo speaks `docker compose`, not
        # the standalone `docker-compose`, everywhere that matters (deploy,
        # rollout, restart, status). It arrives as a Recommends of docker-ce, so
        # omitting it worked by accident — name it so an --no-install-recommends
        # policy cannot silently break every deploy.
        ("Installing Docker",
         "DEBIAN_FRONTEND=noninteractive apt-get install -y -qq "
         "docker-ce docker-ce-cli containerd.io "
         "docker-compose-plugin docker-buildx-plugin"),
        ("Starting Docker service",
         "systemctl enable --now docker"),
        ("Verifying installation",
         "docker --version && docker compose version"),
    ]

    for desc, cmd in steps:
        click.echo(f"\n--- {desc} ---")
        exit_code, _, _ = ssh.run(cmd, stream=True)
        if exit_code != 0:
            raise click.ClickException(f"Step failed: {desc}")

    click.echo(f"\nDocker setup complete ({distro} {codename})")
