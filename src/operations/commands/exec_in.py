"""Run a command inside a container on the droplet.

The gap this fills: `operationsdo droplet ssh` is INTERACTIVE and takes no command, so every
operational one-liner — apply migrations, re-apply audit triggers, run a sync script,
read a revision — had to be done with a hand-rolled `ssh -i <key> root@<ip> "docker
exec ..."`, with the address and key copy-pasted out of the rc each time. That is how
a command ends up pointed at the wrong host.

    operationsdo -c <rc> -t production exec backend -- alembic current
    operationsdo -c <rc> -t production exec backend -- python app/database/addtriggers.py
    operationsdo -c <rc> -t production exec mariadb -- mariadb -u root -e 'SHOW TRIGGERS'

The container argument is resolved leniently: an exact name, else the single running
container whose name CONTAINS it. So `backend` finds `qctms2_backend` without anyone
having to remember the prefix, and an ambiguous match is an error rather than a guess.
"""

import shlex

import click

REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER"]


def resolve_container(ssh, name: str) -> str:
    """Exact name, else the unique running container containing `name`."""
    code, out, _ = ssh.run("docker ps --format '{{.Names}}'", stream=False)
    names = [n.strip() for n in (out or "").replace("\r", "").splitlines() if n.strip()]
    if not names:
        raise click.ClickException("No running containers on the droplet.")
    if name in names:
        return name
    matches = [n for n in names if name in n]
    if len(matches) == 1:
        return matches[0]
    if not matches:
        raise click.ClickException(
            f"No running container matches {name!r}. Running: {', '.join(sorted(names))}"
        )
    raise click.ClickException(
        f"{name!r} matches several containers: {', '.join(sorted(matches))}. Be specific."
    )


def run(ssh, container, command, workdir=None, interactive_tty=False, user=None):
    resolved = resolve_container(ssh, container)
    if resolved != container:
        click.echo(f"container: {resolved}")

    flags = ["-i"]
    if interactive_tty:
        flags.append("-t")
    if workdir:
        flags += ["-w", shlex.quote(workdir)]
    if user:
        flags += ["-u", shlex.quote(user)]

    inner = " ".join(shlex.quote(c) for c in command)
    code, _, err = ssh.run(
        f"docker exec {' '.join(flags)} {shlex.quote(resolved)} {inner}", stream=True
    )
    if code != 0:
        raise click.ClickException(
            f"command exited {code} in {resolved}" + (f": {err.strip()[:300]}" if err.strip() else "")
        )
    return code
