"""`operationsdo run --<section>` — bring up a LOCAL compose stack from one section of the rc.

The rc already describes each
environment as a section (``[production]``, ``[development]``); ``run`` treats any of them as a way
to run the app on this machine:

    operationsdo run                        # [development] (the default)
    operationsdo run --dev --logs           # up detached, then follow logs
    operationsdo run --staging-local        # [staging-local]: production values, *.local domains
    operationsdo run --dev --skip-rebuild   # just make sure it is up, no teardown/build
    operationsdo run --dev --down           # tear it down
    operationsdo run --dev --print-env      # what compose would see (secrets masked)
    operationsdo run --dev -- --no-deps core-backend   # after `--`: straight to `compose up`
    operationsdo run --staging-local --core:backend --scraper:backend:worker   # only those services

Selecting services: ``--<group>`` runs every service of a group, ``--<group>:<part>[:<part>...]`` only
those parts (several selections may be given). A group is a ``RUN_GROUP_<NAME>`` key in the section
(space-separated services, each ``service`` or ``part=service``); without one, the services named
``<group>`` or ``<group>-*`` form it. A part is matched, in order, as: an alias (``part=``), a service
name, ``<group>-<part>``, the one service ending ``-<part>``. Their ``depends_on`` come up too
(compose does that). With a selection nothing else is torn down: ``--down`` stops and removes only
the selection, a rebuild rebuilds only it. Services behind a compose profile can be selected.

Flag → section: ``--dev`` = ``[development]``, ``--prod`` = ``[production]``, ``--stagging`` =
``--staging``; any other ``--<name>`` is ``[<name>]``. With several rcs under devops/operationsdo/,
``--<rc stem>`` picks one (``--core`` → core.operationsdorc).

Keys ``run`` reads from the section (never passed on as env — see LOCAL_ONLY_KEYS):

``COMPOSE_FILE``             space-separated compose files, relative to the repo root.
``INHERIT``                  a section whose values come first (``production``). Its https URLs on
                             the production ``APP_DOMAIN`` are rewritten to http on this section's
                             ``APP_DOMAIN``, and ``AUTO_MIGRATE`` is forced to 0. ``<rc stem>:<section>``
                             inherits from ANOTHER rc in the same folder (``suite:production``): an app
                             that shares a suite's droplet keeps its run sections in its own rc and its
                             production values in one place.
``HOSTS``                    names /etc/hosts needs; default ``APP_DOMAIN`` + ``api.APP_DOMAIN``.
``CADDY_HTTP_FALLBACK_PORT`` used when another stack holds ``CADDY_HTTP_PORT`` (default 80 → 8081).
``DEVMAIL_COMPOSE``          the shared tahidromos compose, when it is not in a sibling checkout.
``RUN_GROUP_<NAME>``         the services ``--<name>`` / ``--<name>:<part>`` select (see above).

Everything else in the section (plus ``[DEFAULT]``, minus the orchestration keys) is exported into
the ``docker compose`` process, where the compose files' ``${VAR:-default}`` interpolation reads it.
Nothing is written to disk. ``${VAR}`` inside a value expands against the same env, plus
``LOCAL_PORT_SUFFIX`` (``""`` on port 80, ``":8081"`` on the fallback).

A fresh clone without the real (gitignored) rc runs from the tracked ``.example`` — but only for a
section that inherits nothing, because only those are free of secrets.
"""

from __future__ import annotations

import configparser
import json
import os
import re
import shlex
import socket
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import click

from operations.config import LOCAL_ONLY_KEYS
from operations.commands import run_built

#: A section answers to its own name (`--local` runs [local]) and, if it says so, to its aliases:
#: ``RUN_ALIAS = dev`` in [development] makes `--dev` run it too. Nothing is hardcoded: the rc decides.
RUN_ALIAS_KEY = "RUN_ALIAS"

#: The spellings `run` understood before RUN_ALIAS (≤ 0.66). Still honoured, so no rc breaks, but only for an
#: alias the rc does not declare itself and only when the section exists; `run` then says to add RUN_ALIAS.
LEGACY_ALIASES = {"dev": "development", "prod": "production", "stagging": "staging", "stagging-local": "staging-local"}

#: Sections that describe the rc, not an environment — never runnable.
NON_RUN_SECTIONS = {"images", "app", "security", "runner", "queue", "cache", "deployment_description"}

#: /etc/hosts may only point names under these suffixes at 127.0.0.1. Anything else would shadow a
#: real domain on this machine — the production site — which is precisely what must never happen.
LOCAL_SUFFIXES = (".local", ".test", ".localhost", ".internal")

#: A dev compose that joins an external network named ``*_dev_mail`` (or ``DEVMAIL_NETWORK``) uses the
#: shared devmail server, and `run` makes sure it is up before the stack starts.
DEVMAIL_SUFFIX = "_dev_mail"

#: ``RUN_GROUP_CORE = backend frontend worker=backend-worker`` — what ``--core[:part]`` selects.
RUN_GROUP_PREFIX = "RUN_GROUP_"

#: Keys that steer `run` itself and never reach compose.
RUN_CONTROL_PREFIXES = (RUN_GROUP_PREFIX, RUN_ALIAS_KEY)

_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}")
_SECRET_KEY = re.compile(r"SECRET|PASSWORD|PASSWD|TOKEN|API_KEY|_KEY$|_B64$|URI|DSN|URL$", re.I)


# ── the rc ───────────────────────────────────────────────────────────────────────────────────────


#: what `[DEFAULT]` is renamed to when a section's own keys are read without it
DEFAULT_AS_SECTION = "rc-defaults-read-as-a-plain-section"


def _parser(path: Path, *, without_defaults: bool = False) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str
    lines = []
    for line in path.read_text().splitlines():
        # `[[fail2ban]]` sub-sections are ops' own syntax, not INI.
        if line.lstrip().startswith("[["):
            continue
        if without_defaults and line.strip() == "[DEFAULT]":
            line = f"[{DEFAULT_AS_SECTION}]"
        lines.append(line)
    parser.read_string("\n".join(lines))
    return parser


def _clean(value: str) -> str:
    return value.strip().strip('"').strip("'")


def runnable_sections(path: Path) -> list[str]:
    return [s for s in _parser(path).sections() if s not in NON_RUN_SECTIONS and not s.startswith("storybook")
            and not s.startswith("rotation")]


def section_aliases(path: Path) -> dict[str, str]:
    """alias → section, from each runnable section's own ``RUN_ALIAS`` (comma or space separated).

    An alias may not be another section's name or another section's alias: the flag would be ambiguous."""
    own = _parser(path, without_defaults=True)
    sections = runnable_sections(path)
    aliases: dict[str, str] = {}
    for section in sections:
        if section not in own:
            continue
        for alias in own[section].get(RUN_ALIAS_KEY, "").replace(",", " ").split():
            if alias in sections or alias in aliases:
                raise click.UsageError(
                    f"{path.name}: RUN_ALIAS {alias!r} in [{section}] is already "
                    f"{'a section' if alias in sections else f'the alias of [{aliases[alias]}]'}.")
            aliases[alias] = section
    return aliases


def legacy_aliases(declared: dict[str, str], sections: list[str]) -> dict[str, str]:
    """The ≤ 0.66 spellings this rc still gets: not declared by it, not a section of its own, target present."""
    return {a: s for a, s in LEGACY_ALIASES.items()
            if a not in declared and a not in sections and s in sections and s not in declared.values()}


def section_values(path: Path, name: str) -> dict[str, str]:
    """``[DEFAULT]`` + the section, keys upper-cased — the same view `load_config` gives."""
    parser = _parser(path)
    if name not in parser:
        raise click.UsageError(
            f"{path.name} has no [{name}] section. Runnable here: {', '.join(runnable_sections(path)) or 'none'}.")
    return {k.upper(): _clean(v) for k, v in parser[name].items()}


def own_values(path: Path, name: str) -> dict[str, str]:
    """Only the keys the section itself sets: not the ones it gets from ``[DEFAULT]``, but yes the ones
    it sets again over ``[DEFAULT]``.

    Why the file is read with ``[DEFAULT]`` renamed: configparser merges ``[DEFAULT]`` into every
    section, so "is this key also in [DEFAULT]" cannot tell an override from an inherited value.
    Until 0.61.1 it dropped every key [DEFAULT] also had — a run section with ``INHERIT = development``
    that set its own database URI (found 2026-12-07) silently got [DEFAULT]'s PRODUCTION
    database through the inherited section instead of its own local one.
    """
    parser = _parser(path, without_defaults=True)
    return {k.upper(): _clean(v) for k, v in parser[name].items()}


def repo_root(rc: Path) -> Path:
    rc = rc.resolve()
    if rc.parent.name == "operationsdo":
        grandparent = rc.parent.parent
        if grandparent.name == "devops":
            return grandparent.parent
        if grandparent.parent.name == "devops":
            # Suite layout: devops/<app>/operationsdo/*.operationsdorc
            return grandparent.parent.parent
    return rc.parent


def _rc_files_under_ops(ops_dir: Path) -> tuple[list[Path], list[Path]]:
    real = sorted(ops_dir.glob("*.operationsdorc"))
    examples = sorted(ops_dir.glob("*.operationsdorc.example"))
    return real, examples


def find_rcs(start: Path) -> tuple[Path | None, list[Path], list[Path]]:
    """Walk up from ``start`` to the first directory holding rcs → (root, real rcs, examples)."""
    for d in [start, *start.parents]:
        real: list[Path] = []
        examples: list[Path] = []
        devops = d / "devops"
        std_ops = devops / "operationsdo"
        if std_ops.is_dir():
            r, e = _rc_files_under_ops(std_ops)
            real.extend(r)
            examples.extend(e)
        if devops.is_dir():
            for app_ops in sorted(devops.glob("*/operationsdo")):
                if app_ops.resolve() == std_ops.resolve():
                    continue
                r, e = _rc_files_under_ops(app_ops)
                real.extend(r)
                examples.extend(e)
        if (d / ".operationsdorc").exists():
            real.append(d / ".operationsdorc")
        if real or examples:
            return d, real, examples
    return None, [], []


def _stem(path: Path) -> str:
    """``devops/agros/operationsdo/core.operationsdorc`` → ``agros``; ``devops/operationsdo/core`` → ``core``."""
    name = path.name.removesuffix(".example").removesuffix(".operationsdorc") or "default"
    parent = path.parent
    if parent.name != "operationsdo":
        return name
    grand = parent.parent
    if grand.name == "devops":
        return name
    return grand.name


def choose_rc(explicit: str | None, app: str | None, start: Path) -> tuple[Path, bool]:
    """→ (rc path, is_example). The real rc wins over its example."""
    if explicit:
        path = Path(explicit).expanduser()
        if not path.is_absolute():
            path = (start / path).resolve()
        else:
            path = path.resolve()
        if not path.exists():
            raise click.UsageError(f"-c {explicit}: no such file")
        return path, path.name.endswith(".example")
    root, real, examples = find_rcs(start)
    if root is None:
        raise click.UsageError(
            "No .operationsdorc here or above "
            "(looked for devops/operationsdo and devops/*/operationsdo/*.operationsdorc)."
        )
    by_stem: dict[str, tuple[Path, bool]] = {_stem(e): (e, True) for e in examples}
    by_stem.update({_stem(r): (r, False) for r in real})
    if app:
        if app not in by_stem:
            raise click.UsageError(f"No rc for --{app}. Known: {', '.join('--' + s for s in by_stem)}.")
        return by_stem[app]
    if len(by_stem) == 1:
        return next(iter(by_stem.values()))
    raise click.UsageError(f"Several rcs here — pick one: {', '.join('--' + s for s in sorted(by_stem))}.")


# ── resolving one section into an environment ────────────────────────────────────────────────────


def rewrite_domain(value: str, prod_domain: str, local_domain: str, suffix: str) -> str:
    """``https://api.app.example.com/x`` → ``http://api.app.local:8081/x`` (any subdomain, any path).

    Only URLs with a scheme: a bare domain is as likely to be an email sender or a cookie scope that
    must stay as it is.
    """
    if not prod_domain or not local_domain:
        return value
    pattern = re.compile(r"https?://((?:[A-Za-z0-9-]+\.)*)" + re.escape(prod_domain) + r"(?::\d+)?(?![A-Za-z0-9.-])")
    return pattern.sub(lambda m: f"http://{m.group(1)}{local_domain}{suffix}", value)


def expand(env: dict[str, str], keys: set[str]) -> dict[str, str]:
    """Expand ``${VAR}`` in ``keys``' values against ``env``; unknown names are left alone."""
    out = dict(env)
    for _ in range(5):  # a value may reference another expanded value
        changed = False
        for key in keys:
            new = _VAR.sub(lambda m: out.get(m.group(1), m.group(0)), out[key])
            if new != out[key]:
                out[key], changed = new, True
        if not changed:
            break
    return out


@dataclass
class RunPlan:
    rc: Path
    section: str
    is_example: bool
    root: Path
    compose_files: list[str]
    env: dict[str, str]
    hosts: list[str]
    inherit: str = ""
    control: dict[str, str] = field(default_factory=dict)
    rewritten: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def inherit_section(self) -> str:
        return split_inherit(self.inherit)[1]

    @property
    def prod_data(self) -> bool:
        return self.inherit_section == "production" or self.section == "production"


def split_inherit(inherit: str) -> tuple[str, str]:
    """``production`` → ("", "production"); ``suite:production`` → ("suite", "production")."""
    stem, _, section = inherit.rpartition(":")
    return stem.strip(), section.strip()


def inherit_source(rc: Path, section: str, inherit: str, *, is_example: bool) -> tuple[Path, str]:
    """→ (the rc the inherited values come from, its section). Values with secrets only ever come from
    a real (gitignored) rc: the same rc, or ``<stem>.operationsdorc`` beside it."""
    stem, inherit_section = split_inherit(inherit)
    if not inherit_section:
        raise click.UsageError(f"[{section}] INHERIT = {inherit!r} names no section.")
    if not stem:
        if is_example:
            raise click.UsageError(
                f"[{section}] inherits [{inherit}], which needs the real rc — {rc.name} is the tracked "
                f"template. Bootstrap it: cp {rc.name} {rc.name.removesuffix('.example')} and fill it in.")
        return rc, inherit_section
    source = rc.parent / f"{stem}.operationsdorc"
    if not source.exists():
        raise click.UsageError(
            f"[{section}] inherits [{inherit_section}] from {source.name}, which is not here "
            f"({rc.parent}). It is the real rc — the tracked .example has no values to inherit.")
    if source.resolve() == rc.resolve():
        return rc, inherit_section
    return source, inherit_section


def resolve(rc: Path, section: str, *, is_example: bool, port_suffix: str = "") -> RunPlan:
    raw = section_values(rc, section)
    own = own_values(rc, section)
    inherit = raw.get("INHERIT", "").strip()
    source = source_section = ""
    if inherit:
        source, source_section = inherit_source(rc, section, inherit, is_example=is_example)
    compose_files = raw.get("COMPOSE_FILE", "").split()
    if not compose_files:
        raise click.UsageError(f"[{section}] has no COMPOSE_FILE — list the compose files it runs.")

    env: dict[str, str] = {}
    rewritten: list[str] = []
    notes: list[str] = []
    local_domain = raw.get("APP_DOMAIN", "")
    if inherit:
        base = section_values(source, source_section)
        prod_domain = base.get("APP_DOMAIN", "")
        for key, value in base.items():
            # DROPLET_* describe the host (DROPLET_SSH_KEY_B64 is its private key): never local env.
            if key in LOCAL_ONLY_KEYS or key in own or key.startswith(("DROPLET_", *RUN_CONTROL_PREFIXES)):
                continue
            new = rewrite_domain(value, prod_domain, local_domain, port_suffix)
            if new != value:
                rewritten.append(key)
            env[key] = new
    for key, value in raw.items():
        if key.startswith(RUN_CONTROL_PREFIXES):
            continue
        if key not in LOCAL_ONLY_KEYS and (key in own or key not in env):
            env[key] = value
    env["LOCAL_PORT_SUFFIX"] = port_suffix
    env = expand(env, {k for k in own if not k.startswith(RUN_CONTROL_PREFIXES)} - LOCAL_ONLY_KEYS)

    if source_section == "production" and env.get("AUTO_MIGRATE", "0") != "0":
        notes.append("AUTO_MIGRATE forced to 0 — migrations against production are an operator action (make migrate-prod).")
    if source_section == "production":
        env["AUTO_MIGRATE"] = "0"
    if source and source != rc:
        notes.append(f"values from {source.name} [{source_section}]")

    hosts = raw.get("HOSTS", "").replace(",", " ").split()
    if not hosts and local_domain:
        hosts = [local_domain, f"api.{local_domain}"]
    return RunPlan(rc=rc, section=section, is_example=is_example, root=repo_root(rc),
                   compose_files=compose_files, env=env, hosts=hosts, inherit=inherit,
                   control={k: raw[k] for k in ("DEVMAIL_COMPOSE", "BUILT_FRONTENDS", "BUILT_FRONTEND_NODE_OPTIONS",
                                                 "RUN_BUILD_CACHE_MAX") if raw.get(k)}
                   | {k: v for k, v in raw.items() if k.startswith(RUN_GROUP_PREFIX) and v.strip()},
                   rewritten=sorted(rewritten), notes=notes)


def mask(key: str, value: str) -> str:
    if not value or not _SECRET_KEY.search(key):
        return value
    # URLs keep their shape (scheme, host) — only the credentials go.
    if "://" in value:
        # `*`, not `+`: redis://:password@host has an EMPTY user and still a password.
        return re.sub(r"(://[^:/@\s]*:)[^@\s]+@", r"\1***@", value)
    return value[:3] + "***" if len(value) > 8 else "***"


# ── /etc/hosts ───────────────────────────────────────────────────────────────────────────────────


def missing_hosts(names: list[str], hosts_text: str) -> list[str]:
    present: set[str] = set()
    for line in hosts_text.splitlines():
        parts = line.split("#", 1)[0].split()
        if parts and parts[0] in ("127.0.0.1", "::1"):
            present.update(parts[1:])
    return [n for n in names if n not in present]


def check_local_names(names: list[str]) -> None:
    bad = [n for n in names if not n.endswith(LOCAL_SUFFIXES)]
    if bad:
        raise click.UsageError(
            f"Refusing to point {', '.join(bad)} at 127.0.0.1: /etc/hosts would shadow the real site on this "
            f"machine. Local names must end in {', '.join(LOCAL_SUFFIXES)} — set APP_DOMAIN/HOSTS to one.")


def ensure_hosts(names: list[str], *, dry_run: bool, hosts_file: Path = Path("/etc/hosts")) -> None:
    """Append missing names. On macOS the system password dialog asks; elsewhere, sudo in the terminal."""
    if not names:
        return
    check_local_names(names)
    missing = missing_hosts(names, hosts_file.read_text())
    if not missing:
        click.echo(f"hosts: {' '.join(names)} ✓")
        return
    lines = "".join(f"127.0.0.1\t{n}\n" for n in missing)
    click.echo(f"hosts: adding {' '.join(missing)} to {hosts_file} (needs your password)")
    if dry_run:
        click.echo(lines, nl=False)
        return
    # The lines go through a temp file so nothing user-controlled is spliced into a root shell command.
    with tempfile.NamedTemporaryFile("w", prefix="operationsdo-hosts-", suffix=".txt", delete=False) as tmp:
        tmp.write(lines)
    try:
        append = f"cat {shlex.quote(tmp.name)} >> {shlex.quote(str(hosts_file))}"
        if sys.platform == "darwin":
            script = (f"{append} && dscacheutil -flushcache && killall -HUP mDNSResponder")
            prompt = f"operationsdo wants to add {', '.join(missing)} to /etc/hosts."
            apple = (f"do shell script {_applescript_str(script)} with prompt {_applescript_str(prompt)} "
                     "with administrator privileges")
            proc = subprocess.run(["osascript", "-e", apple], capture_output=True, text=True)
            if proc.returncode != 0:
                raise click.ClickException(
                    f"/etc/hosts was not changed ({proc.stderr.strip() or 'cancelled'}). Re-run, or add by hand:\n{lines}")
        else:
            proc = subprocess.run(["sudo", "sh", "-c", append])
            if proc.returncode != 0:
                raise click.ClickException(f"/etc/hosts was not changed. Add by hand:\n{lines}")
    finally:
        os.unlink(tmp.name)
    click.echo(f"hosts: added {' '.join(missing)}")


def _applescript_str(s: str) -> str:
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


# ── docker ───────────────────────────────────────────────────────────────────────────────────────


class Compose:
    def __init__(self, plan: RunPlan, dry_run: bool = False):
        self.plan, self.dry_run = plan, dry_run
        self.env = {**os.environ, **plan.env}

    def argv(self, *args: str) -> list[str]:
        files = [a for f in self.plan.compose_files for a in ("-f", f)]
        return ["docker", "compose", *files, *args]

    def run(self, *args: str, check: bool = True) -> int:
        argv = self.argv(*args)
        click.echo(f"$ {shlex.join(argv)}", err=True)
        if self.dry_run:
            return 0
        code = subprocess.run(argv, cwd=self.plan.root, env=self.env).returncode
        if check and code != 0:
            raise click.ClickException(f"docker compose {args[0]} exited {code}")
        return code

    def config(self, all_profiles: bool = False) -> dict:
        """The merged compose config. ``all_profiles``: every service, also those behind a profile."""
        argv = self.argv("config", "--format", "json")
        if all_profiles:
            argv[2:2] = ["--profile", "*"]
        proc = subprocess.run(argv, cwd=self.plan.root, env=self.env, capture_output=True, text=True)
        if proc.returncode != 0:
            raise click.ClickException(f"docker compose config failed:\n{proc.stderr.strip()}")
        return json.loads(proc.stdout)


def _docker(*args: str) -> str:
    proc = subprocess.run(["docker", *args], capture_output=True, text=True)
    return proc.stdout.strip() if proc.returncode == 0 else ""


def container_names(cfg: dict) -> list[str]:
    return [s["container_name"] for s in cfg.get("services", {}).values() if s.get("container_name")]


def published_ports(cfg: dict) -> list[str]:
    ports = {str(p["published"]) for s in cfg.get("services", {}).values()
             for p in s.get("ports", []) if p.get("published")}
    return sorted(ports, key=int)


def devmail_network(cfg: dict) -> str:
    """The devmail network this compose joins, or ``""`` when it joins none."""
    wanted = os.environ.get("DEVMAIL_NETWORK", "").strip()
    for net in cfg.get("networks", {}).values():
        name = net.get("name") or ""
        if (wanted and name == wanted) or (not wanted and name.endswith(DEVMAIL_SUFFIX)):
            return name
    return ""


def uses_devmail(cfg: dict) -> bool:
    return bool(devmail_network(cfg))


def port_holder(port: str, ignore: set[str]) -> str:
    """Who holds a host port: a container name, ``"another process"``, or ``""`` when it is free."""
    holders = [n for n in _docker("ps", "--filter", f"publish={port}", "--format", "{{.Names}}").splitlines() if n]
    others = [n for n in holders if n not in ignore]
    if others:
        return others[0]
    if holders:  # only our own containers
        return ""
    with socket.socket() as s:
        s.settimeout(0.3)
        return "another process" if s.connect_ex(("127.0.0.1", int(port))) == 0 else ""


def _devmail_composes(root: Path) -> list[str]:
    """``devmail/docker-compose.yml`` beside this repo, or one folder further out (``../*/devmail``)."""
    found: list[str] = []
    for base in (root.parent, root.parent.parent):
        found += [str(base / "devmail/docker-compose.yml")]
        found += sorted(str(p) for p in base.glob("*/devmail/docker-compose.yml"))
    return found


def ensure_devmail(plan: RunPlan, dry_run: bool, network: str = "") -> None:
    network = network or os.environ.get("DEVMAIL_NETWORK", "").strip()
    if network and _docker("network", "inspect", network, "--format", "{{.Name}}") \
            and _docker("ps", "-q", "--filter", f"network={network}"):
        click.echo("devmail: running (http://localhost:8035)")
        return
    candidates = [plan.control.get("DEVMAIL_COMPOSE", ""), os.environ.get("DEVMAIL_COMPOSE", "")]
    candidates += _devmail_composes(plan.root)
    found = next((c for c in candidates if c and Path(c).is_file()), None)
    if not found:
        raise click.ClickException("devmail is not running and its compose was not found — set DEVMAIL_COMPOSE in the section.")
    click.echo(f"devmail: starting {found}")
    if not dry_run:
        subprocess.run(["docker", "compose", "-f", found, "up", "-d"], check=True)


def pick_caddy_port(plan: RunPlan, cfg: dict, *, skip_rebuild: bool) -> str:
    """The browser-facing port: CADDY_HTTP_PORT unless another stack holds it, then the fallback."""
    if os.environ.get("CADDY_HTTP_PORT"):
        return os.environ["CADDY_HTTP_PORT"]
    ours = set(container_names(cfg))
    caddy = next((c for c in ours if c.endswith("caddy")), "")
    if skip_rebuild and caddy:
        mapped = _docker("port", caddy, "80")  # e.g. 0.0.0.0:8081
        if mapped:
            return mapped.splitlines()[0].rsplit(":", 1)[-1]
    want = plan.env.get("CADDY_HTTP_PORT", "80")
    holder = port_holder(want, ours)
    if not holder:
        return want
    fallback = plan.env.get("CADDY_HTTP_FALLBACK_PORT", "8081")
    click.echo(f"port {want} is held by {holder}; this stack's Caddy will listen on {fallback}")
    return fallback


# ── the command ──────────────────────────────────────────────────────────────────────────────────


def parse_flags(args: list[str]) -> tuple[list[str], list[str]]:
    """Split ``--<name>`` words from what comes after ``--`` (passed to `compose up` untouched)."""
    if "--" in args:
        i = args.index("--")
        names, passthrough = args[:i], args[i + 1:]
    else:
        names, passthrough = args, []
    bad = [a for a in names if not a.startswith("--") or a == "--"]
    if bad:
        raise click.UsageError(f"Unexpected {' '.join(bad)} — compose arguments go after `--`.")
    return [a[2:] for a in names], passthrough


def split_names(names: list[str], rc_stems: set[str],
                aliases: dict[str, str] | None = None) -> tuple[str | None, str | None]:
    """→ (app/rc stem, section). App flags are matched first, then sections (the rc's RUN_ALIAS applied)."""
    aliases = aliases or {}
    app = next((n for n in names if n in rc_stems), None)
    rest = [n for n in names if n != app]
    if len(rest) > 1:
        raise click.UsageError(f"One section per run, got: {', '.join('--' + n for n in rest)}.")
    section = aliases.get(rest[0], rest[0]) if rest else None
    return app, section


def split_selection(names: list[str], rc_stems: set[str], sections: list[str],
                    aliases: dict[str, str] | None = None) -> tuple[str | None, str | None, list[str]]:
    """→ (rc stem, section, selections). ``a:b`` is always a selection; a bare name is an rc stem, then a
    runnable section (the rc's RUN_ALIAS applied), else a group selection."""
    aliases = aliases or {}
    app = next((n for n in names if ":" not in n and n in rc_stems), None)
    rest = [n for n in names if n != app]
    found = [n for n in rest if ":" not in n and aliases.get(n, n) in sections]
    selections = [n for n in rest if n not in found]
    if len(found) > 1:
        raise click.UsageError(f"One section per run, got: {', '.join('--' + n for n in found)}.")
    return app, (aliases.get(found[0], found[0]) if found else None), selections


def run_groups(control: dict[str, str], services: list[str], wanted: set[str]) -> dict[str, list[tuple[str, str]]]:
    """group → [(part, service)]. From ``RUN_GROUP_<NAME>``; a group without one is the services named
    ``<group>`` or ``<group>-*``."""
    groups: dict[str, list[tuple[str, str]]] = {}
    for key, value in control.items():
        if not key.startswith(RUN_GROUP_PREFIX):
            continue
        name = key[len(RUN_GROUP_PREFIX):].lower().replace("_", "-")
        members = []
        for token in value.replace(",", " ").split():
            part, _, service = token.partition("=")
            members.append((part, service) if service else (token, token))
        groups[name] = members
    for name in wanted - set(groups):
        groups[name] = [(s, s) for s in services if s == name or s.startswith(name + "-")]
    return groups


def select_services(selections: list[str], groups: dict[str, list[tuple[str, str]]], services: list[str]) -> list[str]:
    """``core``, ``core:backend``, ``scraper:backend:worker`` → compose service names, in order, unique."""
    chosen: list[str] = []
    for sel in selections:
        name, *parts = sel.split(":")
        members = groups.get(name) or []
        if not members:
            raise click.UsageError(
                f"--{sel}: no group {name!r} — add RUN_GROUP_{name.upper().replace('-', '_')} = <services> to the "
                f"section, or name a section. Groups: {', '.join(sorted(g for g, m in groups.items() if m)) or 'none'}.")
        unknown = [s for _, s in members if s not in services]
        if unknown:
            raise click.UsageError(f"RUN_GROUP_{name.upper().replace('-', '_')} names services the compose files "
                                   f"do not define: {', '.join(unknown)}.")
        if not [p for p in parts if p]:
            picked = [s for _, s in members]
        else:
            picked = []
            for part in parts:
                svc = [s for _, s in members]
                hit = ([s for p, s in members if p == part and p != s] or [s for s in svc if s == part]
                       or [s for s in svc if s == f"{name}-{part}"] or [s for s in svc if s.endswith(f"-{part}")])
                if len(hit) != 1:
                    what = "matches several: " + ", ".join(hit) if hit else "matches nothing"
                    parts_list = ", ".join(p if p == s else f"{p} (= {s})" for p, s in members)
                    raise click.UsageError(f"--{sel}: {part!r} {what}. {name}: {parts_list}.")
                picked.append(hit[0])
        chosen += [s for s in picked if s not in chosen]
    return chosen


class _RunCommand(click.Command):
    """``--built-frontend`` takes its service list ONLY as ``--built-frontend=a,b``: a bare
    ``--built-frontend`` followed by another flag (``--built-frontend -d``) must stay a bare flag."""

    def parse_args(self, ctx, args):
        # Click drops the first bare `--` (end of options) — keep what follows for `compose up` here.
        if "--" in args:
            i = args.index("--")
            args, ctx.meta["run_passthrough"] = list(args[:i]), list(args[i + 1:])
        out = []
        for arg in args:
            if arg.startswith("--built-frontend="):
                out += ["--built-frontend", "--built-frontend-only", arg.split("=", 1)[1] or "*"]
            else:
                out.append(arg)
        return super().parse_args(ctx, out)


@click.command("run", cls=_RunCommand, context_settings={"ignore_unknown_options": True, "allow_extra_args": True})
@click.option("--logs", is_flag=True, help="Up detached, then follow logs (Ctrl-C leaves it running).")
@click.option("-d", "--detach", is_flag=True, help="Up detached and return.")
@click.option("--skip-rebuild", "--no-rebuild", "skip_rebuild", is_flag=True,
              help="No teardown, no build: just make sure the stack is up.")
@click.option("--down", is_flag=True, help="Tear the stack down (compose down --remove-orphans).")
@click.option("--print-env", is_flag=True, help="Print what compose would see (secrets masked) and exit.")
@click.option("--no-hosts", is_flag=True, help="Do not touch /etc/hosts.")
@click.option("--built-frontend", "built_flag", is_flag=True,
              help="Run the frontend(s) from their PRODUCTION image (next build + start) instead of `next dev`. "
                   "`--built-frontend=a,b` limits it to those services. Opt-in, dev only.")
@click.option("--built-frontend-only", "built_only", default=None, hidden=True)
@click.option("--clean-built", is_flag=True,
              help="Remove --built-frontend leftovers (containers, images, override, bounded build cache) and exit.")
@click.option("--all-projects", is_flag=True, help="With --clean-built: every project's leftovers, not just this one.")
@click.argument("args", nargs=-1, type=click.UNPROCESSED)
@click.pass_context
def run_cmd(ctx, logs, detach, skip_rebuild, down, print_env, no_hosts, built_flag, built_only, clean_built,
            all_projects, args):
    """Run the app locally from an rc section: operationsdo run --<section> (--local, --prod-local, …).

    A section runs by its own name; `RUN_ALIAS = dev` in a section also lets `--dev` run it.

    No .env files: the section's COMPOSE_FILE says what to run, its
    values reach compose through the environment (nothing on disk), APP_DOMAIN's names are added to
    /etc/hosts (macOS asks for your password in a dialog). INHERIT = production pulls the production
    values in and rewrites their URLs to the section's .local domain. Default section: development.

    Only some services: --<group> or --<group>:<part>[:<part>...] (RUN_GROUP_<NAME> in the section, else
    the services named <group>-*), e.g. --web:backend --scraper:backend:worker. Nothing else is torn
    down. Compose arguments go after `--`.
    """
    obj = ctx.find_object(dict) or {}
    dry_run = obj.get("dry_run", False)
    built = (built_only or "*") if (built_flag or built_only) else None
    names, passthrough = parse_flags(list(args))
    passthrough = [*ctx.meta.get("run_passthrough", []), *passthrough]
    _, real, examples = find_rcs(Path.cwd())
    stems = {_stem(p) for p in real + examples}
    app = next((n for n in names if ":" not in n and n in stems), None)
    rc, is_example = choose_rc(obj.get("config_path"), app, Path.cwd())
    declared = section_aliases(rc)
    legacy = legacy_aliases(declared, runnable_sections(rc))
    _, section, selections = split_selection(names, stems, runnable_sections(rc), {**legacy, **declared})
    used_legacy = next((n for n in names if n in legacy and legacy[n] == section), None)
    if used_legacy:
        click.echo(f"note: --{used_legacy} works for now; add `RUN_ALIAS = {used_legacy}` to [{section}] in "
                   f"{rc.name} (or run --{section}).", err=True)
    section = section or "development"
    if section not in runnable_sections(rc):
        raise click.UsageError(
            f"{rc.name} has no [{section}] section. Runnable: "
            f"{', '.join('--' + s for s in runnable_sections(rc))}. "
            f"(A section runs by its own name; `RUN_ALIAS = <short>` in it adds a short flag. "
            f"See the ops-run-sections skill to add one.)")

    plan = resolve(rc, section, is_example=is_example)
    compose = Compose(plan, dry_run=dry_run)
    selected: list[str] = []
    if selections:
        every = list(compose.config(all_profiles=True).get("services", {}))
        groups = run_groups(plan.control, every, {s.split(":")[0] for s in selections})
        selected = select_services(selections, groups, every)
    label = f"[{section}] ← {rc.relative_to(plan.root) if rc.resolve().is_relative_to(plan.root) else rc}"
    if is_example:
        label += " (tracked template — no real rc yet)"

    if print_env:
        click.echo(f"# {label}\n# compose: {' '.join(plan.compose_files)}")
        for key in sorted(plan.env):
            click.echo(f"{key}={mask(key, plan.env[key])}")
        if built:
            cfg = compose.config()
            fronts = _built_plan(plan, cfg, built)
            click.echo(f"# --built-frontend override ({len(fronts)} service(s)):")
            text = run_built.render_override(_project(plan, cfg), fronts)
            for line in text.splitlines():
                key, _, value = line.partition(":")
                click.echo(f"{key}:{mask(key.strip(), value)}" if _ else line)
        return
    if clean_built:
        _built_cleanup(plan, None if all_projects else _project(plan, compose.config()), dry_run)
        return
    if down and selected:
        compose.run("rm", "--stop", "--force", *selected)
        return
    if down:
        project = _project(plan, compose.config())
        compose.run("down", "--remove-orphans")
        _built_cleanup(plan, project, dry_run)
        return

    click.echo(f"operationsdo run {label}")
    if plan.prod_data:
        click.secho(f"  !! [{section}] runs against PRODUCTION data (INHERIT = {plan.inherit or section}). "
                    "Writes are real; AUTO_MIGRATE is off.", fg="red", bold=True)
    for note in plan.notes:
        click.echo(f"  note: {note}")

    if selected:
        click.echo(f"  only: {' '.join(selected)} (and what they depend on)")
    cfg = stack_cfg = compose.config()
    if selected:  # judge ports/names on the selection, wherever its profile is
        full = compose.config(all_profiles=True)
        cfg = {**full, "services": {k: v for k, v in full.get("services", {}).items() if k in selected}}
    if not skip_rebuild and not selected:
        compose.run("down", "--remove-orphans", check=False)
        _remove_pinned(container_names(cfg), dry_run)
    port = pick_caddy_port(plan, stack_cfg, skip_rebuild=skip_rebuild)
    # Re-resolve with the real port: URL values (and rewritten production URLs) carry the suffix.
    plan = resolve(rc, section, is_example=is_example, port_suffix="" if port == "80" else f":{port}")
    plan.env["CADDY_HTTP_PORT"] = port
    compose = Compose(plan, dry_run=dry_run)
    if plan.rewritten:
        click.echo(f"  {len(plan.rewritten)} production URL(s) → {plan.env.get('APP_DOMAIN')}: {', '.join(plan.rewritten)}")

    if not skip_rebuild and not selected:
        _check_ports(published_ports(compose.config()), set(container_names(cfg)), dry_run)
    elif not skip_rebuild:  # a selection may join a running stack: only its own ports must be free
        _check_ports(published_ports(cfg), set(container_names(compose.config(all_profiles=True))), dry_run)
    if not no_hosts:
        ensure_hosts(plan.hosts, dry_run=dry_run)
    if uses_devmail(cfg):
        ensure_devmail(plan, dry_run, devmail_network(cfg))

    suffix = plan.env["LOCAL_PORT_SUFFIX"]
    for host in plan.hosts:
        click.echo(f"  http://{host}{suffix}")

    built_services: list[str] = []
    if built:
        # After the port pick: NEXT_PUBLIC_* are baked into the image, so they must carry the suffix.
        cfg_now = compose.config()
        project = _project(plan, cfg_now)
        fronts = _built_plan(plan, cfg_now, built)
        path = run_built.write_override(plan.root, project, run_built.render_override(project, fronts))
        plan.compose_files = [*plan.compose_files, str(path.relative_to(plan.root))]
        compose = Compose(plan, dry_run=dry_run)
        built_services = [f.service for f in fronts]
        for f in fronts:
            click.echo(f"  built frontend: {f.service} ← {f.dockerfile} (production image {run_built.image_name(project, f.service)})")
            if f.missing:
                click.secho(f"    warning: no value for ARG {', '.join(f.missing)}", fg="yellow")
        if not dry_run:
            _docker("image", "prune", "-f", "--filter", run_built.label_filter(project))
        if skip_rebuild:
            stale = [f.service for f in fronts if _image_sha(run_built.image_name(project, f.service)) != f.args_sha]
            if stale:
                click.echo(f"  rebuilding {', '.join(stale)}: no image yet, or its build args changed")
                compose.run("build", *stale)

    build = [] if skip_rebuild else ["--build"]
    passthrough = [*passthrough, *selected]
    if logs:
        compose.run("up", "-d", *build, *passthrough)
        click.echo("Up (detached). Following logs — Ctrl-C detaches, containers keep running.")
        try:
            compose.run("logs", "-f", "--tail=50", *selected, check=False)
        except KeyboardInterrupt:
            pass
    elif detach or skip_rebuild:
        compose.run("up", "-d", *build, *passthrough)
        again = "".join(f" --{n}" for n in [*([app] if app else []), section, *selections])
        click.echo(f"Up (detached). Logs: operationsdo run{again} --skip-rebuild --logs")
    else:
        try:
            compose.run("up", *build, *passthrough, check=False)
        except KeyboardInterrupt:
            pass
        finally:
            if built_services:  # foreground run is over: do not leave the built frontend behind
                compose.run("rm", "-s", "-f", "-v", *built_services, check=False)
                run_built.override_path(plan.root, _project(plan, compose.config())).unlink(missing_ok=True)


def _remove_pinned(names: list[str], dry_run: bool) -> None:
    """A container_name left by another compose project (or by hand) blocks `up`: remove it."""
    for name in names:
        if _docker("container", "inspect", "--format", "{{.Name}}", name):
            click.echo(f"  removing stale container {name}")
            if not dry_run:
                _docker("rm", "-f", name)


def _check_ports(ports: list[str], ours: set[str], dry_run: bool) -> None:
    if dry_run:
        return
    for port in ports:
        holder = port_holder(port, ours)
        if holder:
            hint = f" — docker stop {holder}" if holder != "another process" else ""
            raise click.ClickException(f"host port {port} is already in use by {holder}{hint}")


# ── --built-frontend ─────────────────────────────────────────────────────────────────────────────


def _project(plan: RunPlan, cfg: dict) -> str:
    return cfg.get("name") or plan.root.name


def _built_plan(plan: RunPlan, cfg: dict, wanted: str) -> list[run_built.BuiltFrontend]:
    try:
        chosen = run_built.select(cfg, spec=plan.control.get("BUILT_FRONTENDS", ""), wanted=wanted, root=plan.root)
    except (LookupError, ValueError) as exc:
        raise click.UsageError(str(exc)) from None
    node_options = plan.control.get("BUILT_FRONTEND_NODE_OPTIONS") or run_built.DEFAULT_NODE_OPTIONS
    return run_built.plan_frontends(cfg, chosen, plan.env, node_options)


def _image_sha(image: str) -> str:
    return _docker("image", "inspect", "--format", f'{{{{index .Config.Labels "{run_built.SHA_LABEL}"}}}}', image)


def _built_cleanup(plan: RunPlan, project: str | None, dry_run: bool) -> None:
    """Label-scoped: containers (+ their anonymous volumes), images, override, bounded cache."""
    flt = run_built.label_filter(project)
    containers = [c for c in _docker("ps", "-aq", "--filter", flt).splitlines() if c]
    images = sorted({i for i in _docker("images", "-q", "--filter", flt).splitlines() if i})
    cache_max = plan.control.get("RUN_BUILD_CACHE_MAX") or run_built.DEFAULT_CACHE_MAX
    before = _docker("system", "df", "--format", "{{.Type}}\t{{.Size}}")
    for cmd in run_built.cleanup_commands(project, container_ids=containers, image_ids=images, cache_max=cache_max):
        click.echo(f"$ {shlex.join(cmd)}", err=True)
        if not dry_run:
            subprocess.run(cmd, capture_output=True, text=True)
    removed_files = []
    for path in ([run_built.override_path(plan.root, project)] if project else
                 list((plan.root / run_built.OVERRIDE_DIR).glob("*.built-frontend.yml"))):
        if path.exists():
            removed_files.append(path.name)
            if not dry_run:
                path.unlink()
    who = project or "all projects"
    click.echo(f"built-frontend cleanup ({who}): {len(containers)} container(s), {len(images)} image(s), "
               f"{len(removed_files)} override file(s); build cache capped at {cache_max}. Named volumes untouched.")
    if before and not dry_run:
        click.echo("  docker disk (before → after):")
        after = dict(line.split("\t", 1) for line in
                     _docker("system", "df", "--format", "{{.Type}}\t{{.Size}}").splitlines() if "\t" in line)
        for line in before.splitlines():
            if "\t" in line:
                kind, size = line.split("\t", 1)
                click.echo(f"    {kind}: {size} → {after.get(kind, '?')}")
