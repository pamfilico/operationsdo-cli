"""`operationsdo run --built-frontend` — run the frontend's PRODUCTION image on a local stack.

Spec: docs/specs/run-built-frontend.md. Opt-in: nothing here runs without the flag.

The dev compose starts frontends with `next dev` (bind mounts, anonymous node_modules/.next
volumes). This module writes a compose override, passed LAST, that swaps those services for their
production Dockerfile: NEXT_PUBLIC_* become build args (valued from the service's resolved
environment, so the local port suffix is baked in), the image's own CMD runs, no bind mounts.

Cleanup is scoped by the label ``do.operations.run.built=<project>``. It never touches named
volumes or another project, and never runs ``volume prune`` or ``down -v``.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from pathlib import Path

LABEL = "do.operations.run.built"
SHA_LABEL = "do.operations.run.args-sha"
OVERRIDE_DIR = ".operationsdo/run"
DEFAULT_NODE_OPTIONS = "--max-old-space-size=4096"
DEFAULT_CACHE_MAX = "6GB"

_ARG = re.compile(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)(?:=(.*))?\s*$", re.M | re.I)


@dataclass
class BuiltFrontend:
    service: str
    context: str          # absolute, as compose config reports it
    dockerfile: str       # relative to context
    args: dict[str, str] = field(default_factory=dict)
    missing: list[str] = field(default_factory=list)  # ARGs nothing gave a value to

    @property
    def args_sha(self) -> str:
        blob = json.dumps({"dockerfile": self.dockerfile, "args": self.args}, sort_keys=True)
        return hashlib.sha256(blob.encode()).hexdigest()[:16]


def image_name(project: str, service: str) -> str:
    return f"operationsdo-run/{project}-{service}:built"


def dockerfile_args(text: str) -> dict[str, str | None]:
    """Every ``ARG`` a Dockerfile declares (all stages) → its default, or None."""
    out: dict[str, str | None] = {}
    for name, default in _ARG.findall(text):
        value = default.strip().strip('"').strip("'") if default else None
        if out.get(name) is None:  # first declared default wins
            out[name] = value
    return out


def parse_spec(value: str) -> list[tuple[str, str, str]]:
    """``BUILT_FRONTENDS=svc=path/Dockerfile:context other=...`` → [(svc, dockerfile, context)]."""
    out = []
    for item in value.replace(",", " ").split():
        if "=" not in item or ":" not in item.split("=", 1)[1]:
            raise ValueError(f"BUILT_FRONTENDS entry {item!r}: expected service=dockerfile:context")
        service, rest = item.split("=", 1)
        dockerfile, context = rest.rsplit(":", 1)
        out.append((service.strip(), dockerfile.strip(), context.strip()))
    return out


def detect(cfg: dict) -> list[tuple[str, str, str]]:
    """Next.js services built from ``<dir>/Dockerfile.dev`` that have a sibling ``<dir>/Dockerfile``.

    → [(service, dockerfile relative to context, context)]."""
    found = []
    for name, svc in sorted(cfg.get("services", {}).items()):
        build = svc.get("build") or {}
        context, dockerfile = build.get("context"), build.get("dockerfile") or "Dockerfile"
        if not context or Path(dockerfile).name != "Dockerfile.dev":
            continue
        prod = str(Path(dockerfile).with_name("Dockerfile"))
        app_dir = (Path(context) / dockerfile).parent
        if (Path(context) / prod).is_file() and is_next_app(app_dir):
            found.append((name, prod, context))
    return found


def is_next_app(app_dir: Path) -> bool:
    """A Next.js app: its package.json depends on ``next`` (backends/workers have no package.json)."""
    pkg = app_dir / "package.json"
    if not pkg.is_file():
        return False
    try:
        data = json.loads(pkg.read_text())
    except ValueError:
        return False
    deps = {**(data.get("dependencies") or {}), **(data.get("devDependencies") or {})}
    return "next" in deps


def select(cfg: dict, *, spec: str, wanted: str, root: Path) -> list[tuple[str, str, str]]:
    """Which frontends to build: the rc's BUILT_FRONTENDS, else auto-detect; filtered by ``wanted``
    (``*`` = all, else a comma list of service names)."""
    if spec.strip():
        # spec paths are repo-relative: dockerfile is relative to the repo, make it context-relative
        cands = []
        for service, dockerfile, context in parse_spec(spec):
            ctx = (root / context).resolve()
            df = (root / dockerfile).resolve()
            cands.append((service, str(df.relative_to(ctx)) if df.is_relative_to(ctx) else str(df), str(ctx)))
    else:
        cands = detect(cfg)
    if not cands:
        raise LookupError("no frontend to build: none of this compose's services is built from a "
                          "<dir>/Dockerfile.dev (a Next.js app) with a sibling <dir>/Dockerfile — set BUILT_FRONTENDS="
                          "service=path/Dockerfile:context in the rc section")
    services = cfg.get("services", {})
    unknown = [c[0] for c in cands if c[0] not in services]
    if unknown:
        raise LookupError(f"BUILT_FRONTENDS names {', '.join(unknown)}, not in this compose "
                          f"(services: {', '.join(sorted(services))})")
    if wanted and wanted != "*":
        names = [w.strip() for w in wanted.split(",") if w.strip()]
        known = {c[0] for c in cands}
        bad = [n for n in names if n not in known]
        if bad:
            raise LookupError(f"--built-frontend={','.join(bad)}: not a frontend this can build "
                              f"(candidates: {', '.join(sorted(known))})")
        cands = [c for c in cands if c[0] in names]
    return cands


def plan_frontends(cfg: dict, chosen: list[tuple[str, str, str]], run_env: dict[str, str],
                   node_options: str = DEFAULT_NODE_OPTIONS) -> list[BuiltFrontend]:
    """Value every ARG of each production Dockerfile from the service's resolved environment."""
    out = []
    for service, dockerfile, context in chosen:
        declared = dockerfile_args((Path(context) / dockerfile).read_text())
        env = {k: ("" if v is None else str(v))
               for k, v in (cfg["services"][service].get("environment") or {}).items()}
        bf = BuiltFrontend(service=service, context=context, dockerfile=dockerfile)
        for name, default in declared.items():
            if name == "NODE_OPTIONS":
                bf.args[name] = node_options
            elif env.get(name):
                bf.args[name] = env[name]
            elif run_env.get(name):
                bf.args[name] = run_env[name]
            elif default is None:
                bf.missing.append(name)
        out.append(bf)
    return out


def _q(value: str) -> str:
    return json.dumps(value)  # a JSON string is a valid YAML double-quoted scalar


def render_override(project: str, frontends: list[BuiltFrontend]) -> str:
    lines = [
        "# Generated by `operationsdo run --built-frontend` — do not edit; deleted by `run --down`.",
        "# Spec: operationsdo-cli docs/specs/run-built-frontend.md",
        "services:",
    ]
    for bf in frontends:
        lines += [
            f"  {bf.service}:",
            "    build:",
            f"      context: {_q(bf.context)}",
            f"      dockerfile: {_q(bf.dockerfile)}",
            "      args:",
            *[f"        {k}: {_q(v)}" for k, v in sorted(bf.args.items())],
            "      labels:",
            f"        {LABEL}: {_q(project)}",
            f"        {SHA_LABEL}: {_q(bf.args_sha)}",
            f"    image: {_q(image_name(project, bf.service))}",
            "    command: !reset null",
            "    entrypoint: !reset null",
            "    volumes: !reset []",
            "    environment:",
            "      NODE_ENV: \"production\"",
            "    labels:",
            f"      {LABEL}: {_q(project)}",
        ]
    return "\n".join(lines) + "\n"


def override_path(root: Path, project: str) -> Path:
    return root / OVERRIDE_DIR / f"{project}.built-frontend.yml"


def write_override(root: Path, project: str, text: str) -> Path:
    path = override_path(root, project)
    path.parent.mkdir(parents=True, exist_ok=True)
    # The directory ignores itself, so no repo's .gitignore has to know about it.
    gi = root / ".operationsdo" / ".gitignore"
    if not gi.exists():
        gi.write_text("# operationsdo run — generated, local only\n*\n")
    path.write_text(text)
    return path


def label_filter(project: str | None) -> str:
    return f"label={LABEL}" if project is None else f"label={LABEL}={project}"


def cleanup_commands(project: str | None, *, container_ids: list[str], image_ids: list[str],
                     cache_max: str = DEFAULT_CACHE_MAX) -> list[list[str]]:
    """What `--down` / `--clean-built` runs. ``project=None`` = every project (--all-projects).

    ``docker rm -v`` removes only the containers' ANONYMOUS volumes; named volumes (local
    Postgres/MinIO data) are never touched."""
    cmds: list[list[str]] = []
    if container_ids:
        cmds.append(["docker", "rm", "-f", "-v", *container_ids])
    if image_ids:
        cmds.append(["docker", "image", "rm", "-f", *image_ids])
    cmds.append(["docker", "image", "prune", "-f", "--filter", label_filter(project)])
    cmds.append(["docker", "builder", "prune", "-f", "--keep-storage", cache_max])
    return cmds
