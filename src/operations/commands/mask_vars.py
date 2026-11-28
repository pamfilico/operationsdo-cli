"""`operationsdo gitlab mask-vars` — make every GitLab CI/CD variable that *can* be masked, masked (project + groups).

WHY THIS EXISTS (2026-08-16 ads.example incident audit)
------------------------------------------------------
While ruling GitLab out as the leak source we found that the `pamfilico` GROUP carried six
tokens (`GITLAB_TOKEN`, `DOCKER_REGISTRY_USER/PASSWORD` — DO tokens —, `EXPO_EAS_TOKEN`,
`DIGITALOCEAN_ACCESS_TOKEN`, `DO_REGISTRY_TOKEN`) as plain **unmasked** env vars. Unmasked means
any `echo`, `env`, `set -x`, or a failing command that prints its arguments in ANY job of ANY of
the ~70 projects under that group writes the token into a job log that every project member (and
anyone who ever gets a log) can read. Masking costs nothing and GitLab replaces the value with
`[MASKED]` in logs. We masked them by hand through the API; this command does it repeatably.

WHAT IT DOES
------------
    operationsdo -c <rc> mask-vars                    # project (from GITLAB_REPO_URL) + every parent group
    operationsdo -c <rc> mask-vars --group pamfilico  # only these groups (+ project)
    operationsdo -c <rc> mask-vars --no-project       # groups only
    operationsdo -c <rc> mask-vars --protect          # ALSO set protected=true (see warning)
    operationsdo --dry-run ... mask-vars              # report only

  • Iterates env_var variables; for each unmasked one checks GitLab's maskability rules
    (single line, ≥ 8 chars, charset `A-Za-z0-9+/=@:.~-_`) and PUTs `masked=true` when possible.
    File-type variables cannot be masked (reported, skipped). Values that fail the rules (e-mails,
    short strings, spaces) are reported as "not maskable" so you can decide to move them.
  • Never prints values.

WARNING on --protect: a *protected* variable is only exposed to pipelines on protected
branches/tags. Groups here have dozens of projects whose default branch is `develop`
(unprotected) — protecting a shared token silently breaks their pipelines. Masking is safe;
protection is a deliberate per-variable decision, so it is opt-in and applied to ALL vars touched.
"""

from __future__ import annotations

import re
import urllib.parse

import click

from operations.commands.ci_vars import GITLAB_API, _api_request
from operations.gitlab_access import resolve
from operations.commands.upsert_var import _project_api_id
from operations.config import validate

MASKABLE_RE = re.compile(r"^[A-Za-z0-9+/=@:.~\-_]{8,}$")


def is_maskable(value: str) -> bool:
    return "\n" not in value and bool(MASKABLE_RE.match(value))


def _scopes_from_repo_url(repo_url: str) -> list[str]:
    """`https://gitlab.com/a/b/c.git` -> groups ['a', 'a/b'] (deepest last)."""
    path = re.sub(r"^https?://[^/]+/", "", repo_url.strip())
    path = re.sub(r"^git@[^:]+:", "", path)
    path = re.sub(r"\.git$", "", path).strip("/")
    parts = path.split("/")[:-1]
    return ["/".join(parts[: i + 1]) for i in range(len(parts))]


def mask_scope(token: str, kind: str, scope_id: str, protect: bool, dry_run: bool) -> dict:
    """kind: 'projects' | 'groups'. Returns counters."""
    base = f"{GITLAB_API}/{kind}/{urllib.parse.quote(scope_id, safe='')}/variables"
    status, vars_ = _api_request("GET", base + "?per_page=100", token)
    res = {"masked": 0, "already": 0, "not_maskable": [], "file": [], "errors": []}
    if status != 200:
        res["errors"].append(f"list failed: {status}")
        return res
    for v in vars_:
        key = v["key"]
        if v.get("variable_type") == "file":
            res["file"].append(key)
            continue
        if v.get("masked") and (not protect or v.get("protected")):
            res["already"] += 1
            continue
        if not is_maskable(v.get("value", "")):
            res["not_maskable"].append(key)
            continue
        payload = {"masked": True}
        if protect:
            payload["protected"] = True
        if dry_run:
            click.echo(f"    [dry-run] would mask {key}" + (" + protect" if protect else ""))
            res["masked"] += 1
            continue
        st, body = _api_request("PUT", f"{base}/{key}", token, payload)
        if st == 200:
            res["masked"] += 1
            click.echo(f"    ✓ masked {key}" + (" (protected)" if protect else ""))
        else:
            res["errors"].append(f"{key}: {st} {str(body)[:80]}")
    return res


def run(ctx, groups: tuple[str, ...], include_project: bool, protect: bool) -> None:
    config = ctx.obj.get("config")
    if config is None:
        raise click.UsageError("Config file not found (use -c / -t).")
    validate(config, ["GITLAB_REPO_URL"])
    token = resolve(config)
    dry = ctx.obj["dry_run"]
    scopes: list[tuple[str, str]] = []
    if include_project:
        scopes.append(("projects", urllib.parse.unquote(_project_api_id(config["GITLAB_REPO_URL"]))))
    for g in (groups or _scopes_from_repo_url(config["GITLAB_REPO_URL"])):
        scopes.append(("groups", g))
    total_err = 0
    for kind, sid in scopes:
        click.echo(f"{kind[:-1]} {sid}:")
        r = mask_scope(token, kind, sid, protect, dry)
        click.echo(f"    masked now: {r['masked']}  already ok: {r['already']}  file vars (skip): {len(r['file'])}")
        if r["not_maskable"]:
            click.echo(f"    ⚠ not maskable (short/format/multiline): {', '.join(r['not_maskable'])}")
        for e in r["errors"]:
            click.echo(f"    ✗ {e}")
        total_err += len(r["errors"])
    if total_err:
        raise click.ClickException(f"{total_err} variable(s) could not be updated")
