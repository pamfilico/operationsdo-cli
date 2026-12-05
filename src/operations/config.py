"""Configuration loader for .operationsdorc files."""

import configparser
from pathlib import Path

import click

#: What an rc carrying no ``RC_VERSION`` is treated as.
#:
#: Every rc written before versioning existed is a v0.1 rc: a droplet deployment
#: with ``DROPLET_*`` and ``DEPLOY_PATH`` filled in, and no way to say what the
#: app *is*. Reading the absence of a version as 0.1 rather than as an error is
#: what lets the existing files keep working untouched.
RC_VERSION_DEFAULT = "0.1"

#: What ``operationsdo`` writes into new rc files.
#:
#: 0.2 adds two things 0.1 could not express:
#:
#: ``DEPLOYMENT``
#:     How the app is deployed — ``droplet`` (the 0.1 assumption), ``app-platform``,
#:     ``external`` or ``none``. Anything other than ``droplet`` means the
#:     ``DROPLET_*`` keys are legitimately blank, so the commands that need SSH
#:     can say "this rc does not describe a droplet" instead of "missing key".
#:
#: ``[app]``
#:     A descriptive block — what the app is, which client and parent it belongs
#:     to, what it runs on. An rc used to be purely operational; this is what lets
#:     one exist for an app that is inventoried but not deployed by ops.
RC_VERSION_CURRENT = "0.2"

#: Deployment modes an rc may declare. Only ``droplet`` implies SSH keys.
DEPLOYMENT_MODES = ("droplet", "app-platform", "external", "none")

# Keys that are only used locally for deployment orchestration
# and should NOT be uploaded to the droplet's env file
LOCAL_ONLY_KEYS = {
    # Metadata about the rc itself — never application env.
    "RC_VERSION",
    "DEPLOYMENT",
    "DROPLET_IP",
    "DROPLET_USER",
    "DROPLET_PASSWORD",
    # The SSH deploy key travels in the rc so CI can reach the box. It is a key to the whole host
    # (root), so it must never land in a container's env file.
    "DROPLET_SSH_KEY_B64",
    "DROPLET_SSH_KEY_PATH",
    "DROPLET_SSH_KEY",
    # Shared hosts (operations/tenancy.py): which host, the edge site file, the lock wait.
    "HOST",
    "EDGE_SITE",
    "OPS_LOCK_WAIT",
    # Which apt repository `operationsdo setup` should install Docker from. Describes
    # the HOST, not the app, so it must never reach the droplet's env file.
    "DROPLET_OS",
    "DROPLET_OS_CODENAME",
    "DEPLOY_PATH",
    "GITLAB_TOKEN",
    "GITLAB_REGISTRY_USER",
    "COMPOSE_FILE",
    "COMPOSE_FILE_REGISTRY",
    "ENV_FILE",
    "PUBSUB_WORKER_COUNT",
    "PUBSUB_WORKER_SERVICE",
    "ROLLOUT_START_ON_FAILURE",
    "CADDY_DATA_VOLUME",
    "GITLAB_REPO_URL",
    "GITLAB_BRANCH",
    "OPERATIONS_API_KEY",
    "OPERATIONS_API_URL",
    # Account-wide operations.do key with gitlab:write — manages GitLab connectors
    # (`operationsdo gitlab connectors`, `operationsdo gitlab bind`). Orchestration only.
    "OPERATIONS_GITLAB_API_KEY",
    "OPERATIONS_GITLAB_API_URL",
    "OPERATIONS_GITLAB_CLIENT",
    # DigitalOcean PAT used by `operationsdo do apps` / `operationsdo do databases`. Orchestration credential,
    # exactly like GITLAB_TOKEN — it must never reach the droplet's env file,
    # where a compromised container could read it and reach the whole account.
    "DO_API_TOKEN",
    "DIGITALOCEAN_ACCESS_TOKEN",
    "ROOT_DOMAIN",
    "ROUTING_MODE",
    # `operationsdo run` section plumbing: which section a local run inherits from, the
    # /etc/hosts names, where the shared devmail compose lives. Never application env.
    "INHERIT",
    "HOSTS",
    "DEVMAIL_COMPOSE",
    # `run --built-frontend` (docs/specs/run-built-frontend.md): which frontends to build, the build's
    # Node heap, how much BuildKit cache cleanup keeps.
    "BUILT_FRONTENDS",
    "BUILT_FRONTEND_NODE_OPTIONS",
    "RUN_BUILD_CACHE_MAX",
}


def load_config(path: Path, target: str = "production") -> dict[str, str]:
    """Load and return config from an .operationsdorc file.

    Supports both INI-style (with section headers) and bare KEY=VALUE files.
    The ``target`` selects which INI section to read; keys from [DEFAULT]
    are inherited automatically by configparser.
    """
    if not path.exists():
        raise click.UsageError(f"Config file not found: {path}")
    return parse_config_text(path.read_text(), target)


def parse_config_text(raw: str, target: str = "production") -> dict[str, str]:
    """:func:`load_config` for rc text held in memory (an rc pulled from operations.do)."""
    # Detect bare KEY=VALUE (no section headers) — prepend [DEFAULT]
    has_sections = any(
        line.strip().startswith("[") for line in raw.splitlines() if line.strip()
    )
    if not has_sections:
        raw = "[DEFAULT]\n" + raw

    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(raw)

    # Resolve target section
    if target == "DEFAULT" or target not in parser:
        section = parser.defaults()
    else:
        section = dict(parser[target])

    # Strip surrounding quotes from values and normalize keys to uppercase
    config: dict[str, str] = {}
    for key, value in section.items():
        value = value.strip().strip('"').strip("'")
        config[key.upper()] = value

    return config


def find_config(explicit_path: str | None = None, target: str = "production") -> Path:
    """Locate the .operationsdorc file.

    Resolution order:
    1. Explicit --config path (if provided)
    2. .operationsdorc.<target>  (e.g. .operationsdorc.staging)
    3. .operationsdorc
    """
    if explicit_path:
        return Path(explicit_path)

    cwd = Path.cwd()

    # Check for target-specific file first
    target_file = cwd / f".operationsdorc.{target}"
    if target_file.exists():
        return target_file

    return cwd / ".operationsdorc"


#: SSH needs *a* credential, not a specific one. A droplet reached by key has
#: no password — and after `operationsdo harden` applies [[ssh]] disable_password, it
#: cannot have one. Requiring DROPLET_PASSWORD outright made a correctly
#: hardened, key-only droplet unusable by every SSH command in this CLI.
SSH_CREDENTIAL_KEYS = ("DROPLET_PASSWORD", "DROPLET_SSH_KEY_B64", "DROPLET_SSH_KEY_PATH")


def validate(config: dict[str, str], required_keys: list[str]) -> None:
    """Raise UsageError if any required keys are missing or empty.

    ``DROPLET_PASSWORD`` is special-cased: it is satisfied by any SSH
    credential, because password and key are alternatives rather than both
    being required. Demanding the password specifically is how a key-only box
    — the shape hardening produces — ends up rejected with "missing key" when
    nothing is actually missing.
    """
    missing = []
    for key in required_keys:
        if config.get(key):
            continue
        if key == "DROPLET_PASSWORD" and any(
            config.get(alt) for alt in SSH_CREDENTIAL_KEYS
        ):
            continue
        missing.append(key)
    if missing:
        raise click.UsageError(f"Missing required config keys: {', '.join(missing)}")


def rc_version(config: dict[str, str]) -> str:
    """The rc's declared schema version, defaulting to 0.1 when absent.

    Absence is meaningful rather than broken: every rc written before versioning
    existed describes a droplet deployment, which is exactly what 0.1 means. So
    an unstamped file keeps working and simply reads as the old shape.
    """
    return (config.get("RC_VERSION") or "").strip() or RC_VERSION_DEFAULT


def deployment_mode(config: dict[str, str]) -> str:
    """How this app is deployed: droplet / app-platform / external / none.

    Inferred rather than required, so a v0.1 rc need not be edited: if the file
    declares nothing, having a ``DROPLET_IP`` means ``droplet`` and not having
    one means ``none``. That inference is what makes an rc with deliberately
    blank SSH fields a valid, self-describing document rather than a broken one.
    """
    declared = (config.get("DEPLOYMENT") or "").strip().lower()
    if declared in DEPLOYMENT_MODES:
        return declared
    if declared:
        raise click.UsageError(
            f"DEPLOYMENT={declared!r} is not one of: {', '.join(DEPLOYMENT_MODES)}."
        )
    return "droplet" if (config.get("DROPLET_IP") or "").strip() else "none"


def is_droplet_deployed(config: dict[str, str]) -> bool:
    """Whether the SSH-based commands can be expected to work against this rc."""
    return deployment_mode(config) == "droplet"


def _section(path: Path, name: str) -> dict[str, str] | None:
    """Read one INI section as a plain dict, or ``None`` when it is absent.

    Keys inherited from ``[DEFAULT]`` are filtered out — configparser folds them
    into every section, and an ``[app]`` block that reported the whole rc back
    would be useless.
    """
    if not path.exists():
        return None
    raw = path.read_text()
    if not any(line.strip().startswith("[") for line in raw.splitlines() if line.strip()):
        return None
    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(raw)
    if name not in parser:
        return None
    inherited = set(parser.defaults())
    out = {
        key: parser.get(name, key).strip()
        for key in parser.options(name)
        if key not in inherited
    }
    return out or None


def load_section(path: Path, name: str) -> dict[str, str] | None:
    """Any INI section as a plain dict (``[DEFAULT]`` keys filtered out), or ``None``.

    For sections a command owns outright — ``[storybook]``, ``[storybook.apps]`` — that need no
    parsing beyond key = value.
    """
    return _section(path, name)


#: Backends whose entries are KEY PATTERNS that can be scanned. Anything else
#: (rabbitmq, sqs, sns, kafka, memcached) names queues or topics that are not a
#: Redis keyspace, so the doctor must not try to SCAN them.
SCANNABLE_TYPES = frozenset({"redis", "valkey", "dragonfly", "keydb"})

#: `type = none` is how an app says it has no queue (or no cache) AT ALL, as
#: opposed to having one nobody has documented yet. The distinction matters on a
#: shared cluster: an unattributed namespace can be ruled out for every app that
#: declared `none`, and only the rest need chasing.
ABSENT_TYPES = frozenset({"none", "n/a", "-"})

#: Recognised values for ``type`` in [queue] / [cache]. Not enforced — an
#: unknown value is simply treated as unscannable rather than rejected, because
#: an inventory that refuses to record something you actually run is useless.
QUEUE_TYPES = ("redis", "valkey", "rabbitmq", "sqs", "kafka", "celery", "nats", "sns")
CACHE_TYPES = ("redis", "valkey", "memcached", "dragonfly", "keydb", "in-memory")


def load_queue(path: Path) -> dict[str, str] | None:
    """Load the ``[queue]`` section — the work queues an app consumes.

    New in rc 0.2 and purely additive: an rc without it behaves exactly as
    before, so every v0.1 file keeps working untouched.
    """
    return _section(path, "queue")


def load_cache(path: Path) -> dict[str, str] | None:
    """Load the ``[cache]`` section — the cache keyspace an app owns."""
    return _section(path, "cache")


def parse_key_section(entries: dict[str, str] | None, fallback_uri: str | None = None) -> dict:
    """``[queue]`` / ``[cache]`` as ``{uri, entries: [{environment, role, pattern}]}``.

    Both sections have the same shape on purpose: **one Redis, two roles.** A
    queue and a cache usually live on the SAME cluster — shopapp's
    `dev2_shopapp` list and its `shopapp_cache:*` keys are both on `redistest` —
    and splitting them by section rather than by connection is what lets the
    dashboard say "this cluster is 94% full and 90% of it is cache, none of it
    queue". So `uri` is optional in each and falls back to ``REDIS_URL``.

    ``uri`` and ``type`` are the reserved names; everything else is
    ``name = pattern``, where a dotted name is ``<environment>.<role>`` and a
    bare one applies to every environment. Patterns are globs — what
    ``SCAN MATCH`` takes.

    ``type`` names the technology, defaulting to ``redis``. It exists so the
    file does not silently assume Redis forever: a queue that moves to RabbitMQ
    or SQS, or a cache that moves to Memcached, changes what the patterns MEAN
    (a RabbitMQ queue has no key glob at all) and the dashboard needs to know
    before it tries to SCAN something that is not a keyspace.
    """
    # A section that EXISTS but declares no patterns is not the same as a
    # missing one. `[cache] type = in-memory` is a real answer — it says stop
    # looking for this app on Redis — and collapsing it into "absent" would send
    # the next person back to the codebase to re-derive the thing that was
    # already written down.
    declared = entries is not None
    entries = dict(entries or {})
    uri = entries.pop("uri", None) or entries.pop("URI", None)
    kind = (entries.pop("type", None) or entries.pop("TYPE", None) or "redis").strip().lower()
    # REDIS_URL is only a sensible default for something that IS Redis. An
    # in-memory cache or a RabbitMQ queue inheriting the cluster URI would make
    # the inventory claim an app is on redistest when it is not — the precise
    # false attribution these sections exist to prevent.
    if uri is None and kind not in ABSENT_TYPES and kind in SCANNABLE_TYPES:
        uri = fallback_uri
    parsed = []
    for name, pattern in entries.items():
        environment, _, role = name.partition(".")
        if not role:
            environment, role = None, environment
        parsed.append({
            "environment": environment,
            "role": role,
            "pattern": (pattern or "").strip(),
        })
    return {
        "declared": declared,
        "uri": uri,
        "type": kind,
        # Only a keyspace can be scanned for patterns. A RabbitMQ queue or an
        # SQS URL has no globs to match, so the caller must not try.
        "scannable": kind in SCANNABLE_TYPES,
        "entries": sorted(parsed, key=lambda k: (k["environment"] or "", k["role"])),
    }


def load_key_sections(path: Path, config: dict[str, str] | None = None) -> dict:
    """Both key sections at once, each resolved against ``REDIS_URL``."""
    fallback = (config or {}).get("REDIS_URL")
    return {
        "queue": parse_key_section(load_queue(path), fallback),
        "cache": parse_key_section(load_cache(path), fallback),
    }


def load_app(path: Path) -> dict[str, str] | None:
    """Load the ``[app]`` section — what this app *is*, as opposed to how to deploy it.

    New in rc 0.2. Recognised keys (all optional, all free text):

    ``name`` / ``slug``
        Human name and the operations.do client slug this maps to.
    ``client`` / ``parent``
        The owning client, and its parent client when the app is a sub-application
        of a larger one (``shopapp`` under ``examplesuite``).
    ``role``
        What it does in that group: ``backend``, ``frontend``, ``worker``, ``suite``.
    ``description``
        One line, for the inventory listing.
    ``repo`` / ``stack`` / ``docs``
        Where the code is, what it is built with, where the docs live.

    None of it is validated. This section exists so an rc can describe an app
    that operationsdo inventories but does not deploy, and over-specifying the schema now
    would just make those files harder to write.
    """
    return _section(path, "app")


def load_images(path: Path, target: str = "production") -> dict[str, dict[str, str]] | None:
    """Load the [images] section from an .operationsdorc file.

    Each line: ``service_name = dockerfile_path : context_path``

    Returns a dict like::

        {"frontend": {"dockerfile": "frontend/Dockerfile.prod", "context": "frontend"}, ...}

    Returns ``None`` if no ``[images]`` section exists.
    """
    if not path.exists():
        return None

    raw = path.read_text()

    # Bare KEY=VALUE files can't have [images]
    has_sections = any(
        line.strip().startswith("[") for line in raw.splitlines() if line.strip()
    )
    if not has_sections:
        return None

    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(raw)

    if "images" not in parser:
        return None

    images: dict[str, dict[str, str]] = {}
    # Use parser.options() minus defaults to get only explicit [images] keys
    default_keys = set(parser.defaults().keys())
    for service in parser.options("images"):
        if service in default_keys:
            continue
        value = parser.get("images", service)
        value = value.strip()
        if ":" not in value:
            raise click.UsageError(
                f"Invalid [images] entry for '{service}': expected 'dockerfile : context', got '{value}'"
            )
        dockerfile, context = value.split(":", 1)
        images[service] = {
            "dockerfile": dockerfile.strip(),
            "context": context.strip(),
        }

    return images if images else None


def load_runner(path: Path) -> dict[str, str] | None:
    """Load the ``[runner]`` section from an .operationsdorc file.

    Plain ``key = value`` pairs describing the self-hosted GitLab runner on the
    droplet (see ``operations.commands.runner.DEFAULTS`` for the keys and their
    defaults). Returns ``None`` when the section is absent — that is not an
    error, the defaults alone are enough to stand a runner up.
    """
    if not path.exists():
        return None

    raw = path.read_text()
    has_sections = any(
        line.strip().startswith("[") for line in raw.splitlines() if line.strip()
    )
    if not has_sections:
        return None

    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(raw)
    if "runner" not in parser:
        return None

    default_keys = set(parser.defaults().keys())
    out = {
        key: parser.get("runner", key)
        for key in parser.options("runner")
        if key not in default_keys
    }
    return out or None


def load_deployment_description(path: Path) -> dict[str, str] | None:
    """Load the [deployment_description] section from an .operationsdorc file.

    Returns a dict of key→description pairs, or None if the section doesn't exist.
    """
    if not path.exists():
        return None

    raw = path.read_text()

    has_sections = any(
        line.strip().startswith("[") for line in raw.splitlines() if line.strip()
    )
    if not has_sections:
        return None

    parser = configparser.ConfigParser(interpolation=None)
    parser.read_string(raw)

    if "deployment_description" not in parser:
        return None

    desc: dict[str, str] = {}
    default_keys = set(parser.defaults().keys())
    for key in parser.options("deployment_description"):
        if key in default_keys:
            continue
        value = parser.get("deployment_description", key).strip()
        desc[key] = value

    return desc if desc else None


def flatten_to_env(config: dict[str, str]) -> str:
    """Produce a plain KEY=VALUE string for upload, excluding local-only keys."""
    lines = []
    for key, value in sorted(config.items()):
        if key in LOCAL_ONLY_KEYS:
            continue
        lines.append(f"{key}={value}")
    return "\n".join(lines) + "\n"
