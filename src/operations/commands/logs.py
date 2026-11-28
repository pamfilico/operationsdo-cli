"""Tail, search or attach to container logs on the droplet.

Two ways to name what you want:

* ``SERVICE`` — a compose service (``core-backend``); goes through ``docker compose logs`` with the
  rc's compose file, so scaled replicas (``core-worker``) come back together.
* ``--container NAME`` — any running container, matched leniently like ``operationsdo droplet exec`` (exact name,
  else a unique substring: ``frontend`` → ``trackersuite_frontend``); goes through ``docker logs``.

Everything else is a filter applied ON THE DROPLET, so ``--follow``/``--attach`` stays live:

* ``--grep PATTERN`` (extended regex, case-insensitive) with ``-C N`` lines of context;
* ``--since`` / ``--until`` / ``-t`` timestamps;
* REDACTION by default: logs routinely carry things that log you in — magic-link tokens, URL
  credentials, passwords, provider keys. They are masked before they leave the server; ``--raw``
  turns that off for the rare case the value itself is what you are debugging.
"""

from __future__ import annotations

import re
import shlex

import click

from operations.commands.exec_in import resolve_container

REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD", "DEPLOY_PATH"]

#: sed -E expressions (GNU sed on the droplet). Order matters: the specific ones run first.
#: Each keeps the label and masks the value, so a reader still sees WHAT was logged.
REDACTIONS: tuple[str, ...] = (
    # magic links / verification tokens: token=<hex>, token: '<hex>', "token": "<...>"
    r"s/([?&]token=)[A-Za-z0-9._~-]+/\1***/g",
    r"s/(\btoken[\"']?[[:space:]]*[:=][[:space:]]*[\"']?)[A-Za-z0-9._~-]{12,}/\1***/gI",
    # credentials inside URLs: scheme://user:pass@host
    r"s#([a-z][a-z0-9+.-]*://[^:/@[:space:]]+:)[^@[:space:]]+@#\1***@#gI",
    # password=..., "password": "...", PASSWORD: ...
    r"s/((pass(word)?|passwd|secret|api[_-]?key)[\"']?[[:space:]]*[:=][[:space:]]*[\"']?)[^[:space:]\"',}]+/\1***/gI",
    # bearer tokens and known key shapes
    r"s/(Bearer[[:space:]]+)[A-Za-z0-9._~+/=-]+/\1***/gI",
    r"s/\b(AVNS_|glpat-|dop_v1_|sk-ant-|ops_)[A-Za-z0-9_-]{8,}/\1***/g",
)


#: The same masks as REDACTIONS, for streams processed locally (macOS sed has neither `I` nor
#: `\b`). tests/test_logs.py runs both over the same samples so they cannot drift apart.
REDACTIONS_PY: tuple[tuple["re.Pattern[str]", str], ...] = (
    (re.compile(r"([?&]token=)[A-Za-z0-9._~-]+"), r"\1***"),
    (re.compile(r"(\btoken[\"']?\s*[:=]\s*[\"']?)[A-Za-z0-9._~-]{12,}", re.I), r"\1***"),
    (re.compile(r"([a-z][a-z0-9+.-]*://[^:/@\s]+:)[^@\s]+@", re.I), r"\1***@"),
    (re.compile(r"((pass(word)?|passwd|secret|api[_-]?key)[\"']?\s*[:=]\s*[\"']?)[^\s\"',}]+", re.I), r"\1***"),
    (re.compile(r"(Bearer\s+)[A-Za-z0-9._~+/=-]+", re.I), r"\1***"),
    (re.compile(r"\b(AVNS_|glpat-|dop_v1_|sk-ant-|ops_)[A-Za-z0-9_-]{8,}"), r"\1***"),
)


def redact(line: str) -> str:
    for pattern, repl in REDACTIONS_PY:
        line = pattern.sub(repl, line)
    return line


def _compose_file(config: dict, registry: bool | None) -> str:
    """Pick compose file; registry deploys use COMPOSE_FILE_REGISTRY."""
    if registry is None:
        registry = bool(config.get("COMPOSE_FILE_REGISTRY"))
    if registry and config.get("COMPOSE_FILE_REGISTRY"):
        return config["COMPOSE_FILE_REGISTRY"]
    return config.get("COMPOSE_FILE", "docker-compose.yml")


def _compose_base(config: dict, registry: bool | None) -> str:
    """`cd <DEPLOY_PATH> && docker compose [--env-file F] -f A [-f B ...]`.

    COMPOSE_FILE may list several files (space-separated) — a dev stack is usually common + app —
    and ENV_FILE may be blank, when nothing needs interpolating just to read logs.
    """
    deploy_path = config["DEPLOY_PATH"]
    files = _compose_file(config, registry).split()
    env_file = config.get("ENV_FILE", ".env")
    env = f"--env-file {shlex.quote(env_file)} " if env_file else ""
    file_flags = " ".join(f"-f {shlex.quote(f)}" for f in files)
    return f"cd {shlex.quote(deploy_path)} && docker compose {env}{file_flags}"


def redaction_filter() -> str:
    """The droplet-side sed that masks secrets, line-buffered so a follow stays live."""
    exprs = " ".join(f"-e {shlex.quote(e)}" for e in REDACTIONS)
    return f"sed -u -E {exprs}"


def grep_filter(pattern: str, context: int = 0) -> str:
    ctx = f" -C {int(context)}" if context else ""
    # `|| true`: no match is an answer, not a failure of the command.
    return f"{{ grep --line-buffered -i -E{ctx} -- {shlex.quote(pattern)} || true; }}"


def build_command(
    config: dict,
    *,
    service: str | None = None,
    container: str | None = None,
    tail: int = 100,
    follow: bool = False,
    since: str | None = None,
    until: str | None = None,
    timestamps: bool = False,
    grep: str | None = None,
    context: int = 0,
    raw: bool = False,
    registry: bool | None = None,
) -> str:
    """The exact shell pipeline run on the droplet (pure — unit-tested)."""
    flags = [f"--tail={int(tail)}"]
    if since:
        flags.append(f"--since={shlex.quote(since)}")
    if until:
        flags.append(f"--until={shlex.quote(until)}")
    if timestamps:
        flags.append("--timestamps")
    if follow:
        flags.append("--follow")

    if container:
        source = f"docker logs {' '.join(flags)} {shlex.quote(container)}"
    else:
        source = f"{_compose_base(config, registry)} logs --no-color {' '.join(flags)}"
        if service:
            source += f" {shlex.quote(service)}"

    # docker logs writes the app's stderr to stderr — fold it in, or every traceback is missing.
    pipeline = [f"{source} 2>&1"]
    if not raw:
        pipeline.append(redaction_filter())
    if grep:
        pipeline.append(grep_filter(grep, context))
    return " | ".join(pipeline)


def run(
    ssh,
    config,
    service=None,
    tail=100,
    follow=False,
    since=None,
    registry=None,
    list_services=False,
    container=None,
    until=None,
    timestamps=False,
    grep=None,
    context=0,
    raw=False,
    **kwargs,
):
    """Show (or follow) container logs, filtered and redacted on the droplet."""
    if list_services:
        compose_file = _compose_file(config, registry)
        click.echo(f"Compose file: {compose_file}")
        ssh.run(f"{_compose_base(config, registry)} ps -a", stream=True)
        click.echo("\nRunning containers (for --container):")
        ssh.run("docker ps --format '{{.Names}}\t{{.Status}}\t{{.Image}}'", stream=True)
        return

    if service and container:
        raise click.UsageError("Give a compose SERVICE or --container, not both.")

    resolved = resolve_container(ssh, container) if container else None
    if container and resolved != container:
        click.echo(f"container: {resolved}", err=True)

    cmd = build_command(
        config,
        service=service,
        container=resolved,
        tail=tail,
        follow=follow,
        since=since,
        until=until,
        timestamps=timestamps,
        grep=grep,
        context=context,
        raw=raw,
        registry=registry,
    )
    # masked_locally: the caller masks the stream itself (`operationsdo app … --dev`), so the
    # droplet-side sed is skipped without the output being raw.
    if raw and not kwargs.get("masked_locally"):
        click.echo("warning: --raw — secrets in these logs are NOT masked.", err=True)
    if kwargs.get("verbose"):
        click.echo(f"$ {cmd}", err=True)
    code, _, _ = ssh.run(cmd, stream=True)
    if code not in (0, None):
        raise click.ClickException(f"log command exited {code}")
