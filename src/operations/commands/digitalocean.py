"""`operationsdo app <client> <subapp> <command> [--prod|--dev]` — operate ONE app by its
operations.do identity instead of by an rc path.

    operationsdo app trackersuite trackerapp logs core-frontend --prod --since 2h -g "email sent"
    operationsdo app trackersuite trackerapp logs core-backend --dev -f
    operationsdo app trackersuite trackerapp containers --prod
    operationsdo app trackersuite trackerapp health --prod
    operationsdo app trackersuite trackerapp evidence --prod --since 2h -g "smtp|error" -o /tmp/ev.md

Resolution — the ids live in the repo's rc, not in your head:

* CLIENT matches the rc's ``[app] parent`` (slug) or ``[app] parent_id`` (operations.do id);
* SUBAPP matches ``[app] slug`` / ``[app] client`` or the rc's ``OPERATIONS_CLIENT_ID``;
* candidates: ``devops/operationsdo/*.operationsdorc`` and ``./.operationsdorc`` under the current
  directory (``--rc`` overrides). ``--dev`` may fall back to the tracked ``.example`` — the
  ``[development]`` section carries no secrets, so a fresh clone can read it.

Targets — the same command, two places:

* ``--prod`` → the ``[production]`` section, over SSH to the droplet (secrets masked there);
* ``--dev``  → the ``[development]`` section, against the local compose stack in the repo root
  (``COMPOSE_FILE`` may list several files; masking happens locally).

Extending: write a function taking ``(target, **options)``, decorate it with ``@app_command(...)``
(which adds ``--prod/--dev``), and use ``target.shell()`` / ``target.config``. Nothing else changes.
"""

from __future__ import annotations

import configparser
import contextlib
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import click

from operations.commands import logs as logs_cmd
from operations.config import load_config

TARGET_SECTIONS = {"prod": "production", "dev": "development", "local": "local"}

#: The targets that are the local compose stack on this machine, not the droplet.
LOCAL_TARGETS = ("dev", "local")


# ── identity → rc ────────────────────────────────────────────────────────────────────────────────


def _parse(path: Path) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    # `[[fail2ban]]` sub-sections are ops' own syntax, not INI.
    text = "\n".join(l for l in path.read_text().splitlines() if not l.lstrip().startswith("[["))
    parser.read_string(text)
    return parser


def identity(path: Path) -> dict[str, str]:
    """Who an rc describes: client/parent slugs and ids. Missing keys are empty strings."""
    p = _parse(path)
    app = p["app"] if "app" in p else {}
    default = p.defaults()
    return {
        "slug": (app.get("slug") or app.get("client") or "").strip(),
        "client": (app.get("client") or app.get("slug") or "").strip(),
        "parent": (app.get("parent") or "").strip(),
        "parent_id": (app.get("parent_id") or "").strip(),
        "client_id": (default.get("OPERATIONS_CLIENT_ID") or "").strip(),
    }


def candidate_rcs(root: Path, include_examples: bool) -> list[Path]:
    found = sorted((root / "devops/operationsdo").glob("*.operationsdorc"))
    if (root / ".operationsdorc").exists():
        found.append(root / ".operationsdorc")
    if include_examples:
        real = {f.name for f in found}
        found += [e for e in sorted((root / "devops/operationsdo").glob("*.operationsdorc.example"))
                  if e.name.removesuffix(".example") not in real]
    return found


def matches(ident: dict[str, str], client: str, subapp: str) -> bool:
    return (client in {ident["parent"], ident["parent_id"]} - {""}
            and subapp in {ident["slug"], ident["client"], ident["client_id"]} - {""})


def resolve_rc(client: str, subapp: str, *, root: Path, rc: str | None, include_examples: bool) -> Path:
    if rc:
        path = Path(rc)
        if not path.exists():
            raise click.UsageError(f"--rc {rc}: no such file")
        return path
    rcs = candidate_rcs(root, include_examples)
    hits = [p for p in rcs if matches(identity(p), client, subapp)]
    if len(hits) == 1:
        return hits[0]
    if not hits:
        known = [f"{identity(p)['parent'] or '-'} {identity(p)['slug'] or '-'}  ({p.relative_to(root)})"
                 for p in rcs]
        raise click.UsageError(
            f"No rc here describes {client} / {subapp}.\n"
            f"Known: {'; '.join(known) or 'none'} — set [app] parent / slug (or parent_id and "
            f"OPERATIONS_CLIENT_ID) in the rc, or pass --rc.")
    raise click.UsageError(f"{client} / {subapp} matches several rcs: {', '.join(map(str, hits))}")


# ── targets ──────────────────────────────────────────────────────────────────────────────────────


class LocalShell:
    """The `ssh.run` interface, on this machine, in the repo root. Masks output itself."""

    def __init__(self, cwd: Path, redact: bool = True):
        self.cwd, self.redact = cwd, redact

    def run(self, command: str, stream: bool = True) -> tuple[int, str, str]:
        proc = subprocess.Popen(command, shell=True, cwd=self.cwd, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=1)
        out: list[str] = []
        assert proc.stdout is not None
        try:
            for line in proc.stdout:
                line = logs_cmd.redact(line) if self.redact else line
                if stream:
                    sys.stdout.write(line)
                    sys.stdout.flush()
                else:
                    out.append(line)
        except KeyboardInterrupt:
            proc.terminate()
        return proc.wait(), "".join(out), ""


@dataclass
class Target:
    """One app in one environment: the rc section plus a way to run commands there."""

    client: str
    subapp: str
    name: str  # "prod" | "dev" | "local"
    rc_path: Path
    root: Path
    config: dict = field(default_factory=dict)
    dry_run: bool = False
    verbose: bool = False

    @property
    def is_local(self) -> bool:
        return self.name in LOCAL_TARGETS

    @contextlib.contextmanager
    def shell(self, redact: bool = True):
        if self.is_local:
            yield LocalShell(self.root, redact=redact)
            return
        from operations.context import _open_ssh

        with _open_ssh(self.config, self.dry_run, self.verbose) as ssh:
            yield ssh

    def label(self) -> str:
        return f"{self.client}/{self.subapp} [{self.name}] ← {self.rc_path}"


def build_target(ctx: click.Context, target_name: str) -> Target:
    obj = ctx.find_object(dict) or {}
    client, subapp = obj["do_client"], obj["do_subapp"]
    root = Path.cwd()
    rc_path = resolve_rc(client, subapp, root=root, rc=obj.get("do_rc"),
                         include_examples=(target_name in LOCAL_TARGETS))
    section = TARGET_SECTIONS[target_name]
    config = load_config(rc_path, section)
    if target_name in LOCAL_TARGETS:
        # Local stack: the repo root is the deploy path; the dev compose files come from the rc.
        config.setdefault("DEPLOY_PATH", str(root))
        config["DEPLOY_PATH"] = str(root)
        config.setdefault("COMPOSE_FILE", "docker-compose.yml")
        config.setdefault("ENV_FILE", "")
        config.pop("COMPOSE_FILE_REGISTRY", None)
    return Target(client, subapp, target_name, rc_path, root, config,
                  dry_run=obj.get("dry_run", False), verbose=obj.get("verbose", False))


def app_command(*args, **kwargs):
    """Register a subcommand of `operationsdo app <client> <subapp>` with --prod/--dev/--local."""

    def decorator(fn):
        @click.option("--prod", "target_name", flag_value="prod", default=True,
                      help="The [production] section, on the droplet (default).")
        @click.option("--dev", "target_name", flag_value="dev",
                      help="The [development] section, the local compose stack.")
        @click.option("--local", "target_name", flag_value="local",
                      help="The [local] section, the local compose stack (data on this machine).")
        @click.pass_context
        def wrapper(ctx, target_name, **options):
            target = build_target(ctx, target_name)
            if target.verbose:
                click.echo(target.label(), err=True)
            return fn(target, **options)

        wrapper.__name__ = fn.__name__
        wrapper.__doc__ = fn.__doc__
        # Options stacked under @app_command were recorded on `fn`; hand them to the command.
        wrapper.__click_params__ = getattr(wrapper, "__click_params__", []) + getattr(fn, "__click_params__", [])
        return digitalocean_group.command(*args, **kwargs)(wrapper)

    return decorator


@click.group("digitalocean")
@click.argument("client")
@click.argument("subapp")
@click.option("--rc", "rc", default=None, help="Use this rc instead of resolving CLIENT/SUBAPP.")
@click.pass_context
def digitalocean_group(ctx, client, subapp, rc):
    """Operate one app by its operations.do identity: operationsdo app CLIENT SUBAPP COMMAND.

    CLIENT and SUBAPP are slugs or ids, matched against the repo's rc ([app] parent/slug,
    [app] parent_id, OPERATIONS_CLIENT_ID). Add --prod (default) or --dev to any command.
    """
    obj = ctx.ensure_object(dict)
    obj.update(do_client=client, do_subapp=subapp, do_rc=rc)


# ── commands ─────────────────────────────────────────────────────────────────────────────────────


@app_command("logs")
@click.argument("service", required=False)
@click.option("-n", "--tail", default=100, show_default=True)
@click.option("-f", "--follow", "--attach", "follow", is_flag=True, help="Stream live (Ctrl-C detaches).")
@click.option("--since", default=None, help="e.g. 10m, 2h, 2026-10-15T09:00:00")
@click.option("--until", default=None)
@click.option("-t", "--timestamps", is_flag=True)
@click.option("--container", default=None, help="Any container instead of a compose service.")
@click.option("-g", "--grep", "grep", default=None, help="Extended regex, case-insensitive.")
@click.option("-C", "--context", default=0, show_default=True)
@click.option("--raw", is_flag=True, help="Do NOT mask secrets.")
def do_logs(target: Target, service, tail, follow, since, until, timestamps, container, grep,
            context, raw):
    """Tail, search or attach to logs — same flags as `operationsdo droplet logs`, secrets masked."""
    with target.shell(redact=not raw) as sh:
        logs_cmd.run(sh, target.config, service=service, tail=tail, follow=follow, since=since,
                     until=until, timestamps=timestamps, container=container, grep=grep,
                     context=context,
                     # local masking happens in LocalShell; the droplet masks with sed
                     raw=raw or target.is_local, masked_locally=target.is_local and not raw,
                     verbose=target.verbose)


@app_command("containers")
def do_containers(target: Target):
    """Compose services and running containers, with status."""
    with target.shell() as sh:
        logs_cmd.run(sh, target.config, list_services=True)


def _health_urls(target: Target, port: str | None) -> list[str]:
    urls = [u.strip() for u in target.config.get("HEALTHCHECK_URLS", "").split(",") if u.strip()]
    if port and target.is_local:
        from urllib.parse import urlsplit, urlunsplit

        urls = [urlunsplit(urlsplit(u)._replace(netloc=f"{urlsplit(u).hostname}:{port}")) for u in urls]
    return urls


@app_command("health")
@click.option("--port", default=None, help="--dev: the local edge's host port, if not 80.")
@click.option("--timeout", default=20, show_default=True)
def do_health(target: Target, port, timeout):
    """GET every HEALTHCHECK_URLS entry of the target's section; exit 1 if any is >= 400."""
    urls = _health_urls(target, port)
    if not urls:
        raise click.ClickException(f"[{TARGET_SECTIONS[target.name]}] has no HEALTHCHECK_URLS")
    failed = 0
    for url in urls:
        start = time.monotonic()
        try:
            with urllib.request.urlopen(url, timeout=timeout) as resp:
                code = resp.status
        except urllib.error.HTTPError as e:
            code = e.code
        except Exception as e:  # noqa: BLE001
            code = f"ERR {type(e).__name__}"
        ms = int((time.monotonic() - start) * 1000)
        ok = isinstance(code, int) and code < 400
        failed += 0 if ok else 1
        click.echo(f"  {'✓' if ok else '✗'} {code!s:>5}  {ms:>5}ms  {url}")
    if failed:
        raise click.ClickException(f"{failed} of {len(urls)} health URL(s) failing")
    click.echo(f"all {len(urls)} healthy")


DEFAULT_EVIDENCE_PATTERN = r"error|exception|traceback|failed|refused|timeout|denied| 5[0-9][0-9] "


@app_command("evidence")
@click.option("--since", default="1h", show_default=True)
@click.option("-g", "--grep", "grep", default=DEFAULT_EVIDENCE_PATTERN, show_default=True)
@click.option("-C", "--context", default=2, show_default=True)
@click.option("--tail", "tail_lines", default=40, show_default=True, help="Unfiltered tail per container.")
@click.option("--max-matches", default=200, show_default=True, help="Cap matched lines per container.")
@click.option("-q", "--question", default="", help="What you are trying to answer — heads the pack.")
@click.option("-o", "--output", type=click.Path(dir_okay=False), default=None,
              help="Write markdown here (default: stdout).")
def do_evidence(target: Target, since, grep, context, tail_lines, max_matches, question, output):
    """A markdown evidence pack (containers, matches per container, unfiltered tails) to hand an LLM.

    Masked like every other log path. Pair it with the incident-report template of the
    operationsdo-prod-logs skill.
    """
    with target.shell() as sh:
        def capture(cmd: str) -> str:
            code, out, err = sh.run(cmd, stream=False)
            return logs_cmd.redact(out or "") + (logs_cmd.redact(err) if err else "")

        listing = capture("docker ps --format '{{.Names}}\t{{.Status}}\t{{.Image}}'")
        containers = [l.split("\t")[0] for l in listing.splitlines() if "\t" in l]
        if target.is_local:  # the laptop runs many stacks — keep this app's containers only
            ps = capture(f"{logs_cmd._compose_base(target.config, None)} ps --format '{{{{.Name}}}}'")
            mine = {l.strip() for l in ps.splitlines() if l.strip()}
            containers = [c for c in containers if c in mine]
            listing = "\n".join(l for l in listing.splitlines() if l.split("\t")[0] in mine)
        parts = [
            "# Evidence pack" + (f" — {question}" if question else ""),
            "",
            f"- app: `{target.client}/{target.subapp}`  ·  target: `{target.name}`  ·  rc: `{target.rc_path}`",
            f"- window: last `{since}`  ·  pattern: `{grep}`",
            f"- collected: {time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} with "
            f"`operationsdo app … evidence` (secrets masked)",
            "", "## Containers", "```", listing.rstrip(), "```",
        ]
        for c in containers:
            matched_cmd = logs_cmd.build_command(target.config, container=c, tail=100000, since=since,
                                                 timestamps=True, grep=grep, context=context,
                                                 raw=target.is_local)
            tail_cmd = logs_cmd.build_command(target.config, container=c, tail=tail_lines, since=since,
                                              timestamps=True, raw=target.is_local)
            matched = capture(matched_cmd).rstrip().splitlines()[-max_matches:]
            parts += ["", f"## {c} — matching `{grep}`", "```", "\n".join(matched) or "(no matching lines)", "```",
                      "", f"## {c} — last {tail_lines} lines", "```", capture(tail_cmd).rstrip() or "(empty)", "```"]
    text = "\n".join(parts) + "\n"
    if output:
        Path(output).write_text(text)
        click.echo(f"wrote {output} ({text.count(chr(10))} lines, {len(containers)} containers)")
    else:
        click.echo(text)
