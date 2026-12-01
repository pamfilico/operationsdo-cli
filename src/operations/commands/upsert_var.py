"""Upload each *.operationsdorc as a GitLab CI/CD FILE variable (create-or-replace).

Companion to ``ci_vars`` (which pushes one env_var per rc KEY). This command uploads the WHOLE
rc file as a single GitLab **File**-type CI/CD variable, so a CI job can later do e.g.::

    operationsdo -c "$SUITE_OPERATIONSDORC" -t production deploy --registry

For every ``devops/operationsdo/*.operationsdorc`` it finds, it upserts a File variable keyed by the
filename uppercased (``suite.operationsdorc`` -> ``SUITE_OPERATIONSDORC``), authenticating with the
``GITLAB_TOKEN`` inside that same rc and targeting the project derived from its ``GITLAB_REPO_URL``.
"""

import re
import urllib.parse
from pathlib import Path

import click

from operations.config import load_config
from operations.commands.ci_vars import GITLAB_API, _api_request
from operations.gitlab_access import resolve

REQUIRED_KEYS = ["GITLAB_REPO_URL"]


def _project_api_id(repo_url: str) -> str:
    """Turn a GitLab repo URL into the URL-encoded ``namespace%2Fproject`` API id.

    Handles both ``https://gitlab.com/ns/sub/proj.git`` and ``git@gitlab.com:ns/sub/proj.git``.
    """
    path = repo_url.strip()
    path = re.sub(r"^https?://", "", path)          # drop scheme
    path = re.sub(r"^git@[^:]+:", "", path)         # drop git@host:
    path = re.sub(r"^[^/]*gitlab\.com/", "", path)  # drop leading gitlab.com host (https form)
    path = re.sub(r"\.git$", "", path)              # drop trailing .git
    path = path.strip("/")
    return urllib.parse.quote(path, safe="")


def _var_name(path: Path) -> str:
    """``suite.operationsdorc`` -> ``SUITE_OPERATIONSDORC`` (non-alphanumerics -> ``_``); a bare
    ``.operationsdorc`` -> ``OPERATIONSDORC`` (what CI reads), never ``_OPERATIONSDORC``."""
    return re.sub(r"[^A-Za-z0-9]", "_", path.name.lstrip(".")).upper()


def _upsert_file_var(token, project_id, key, value, protected=True, dry_run=False):
    """Create or replace a single GitLab CI/CD FILE variable in the given project."""
    base_url = f"{GITLAB_API}/projects/{project_id}/variables"

    if dry_run:
        click.echo(f"  [dry-run] upsert {key} (file, {len(value)} bytes, protected={protected})")
        return

    payload = {
        "key": key,
        "value": value,
        "variable_type": "file",
        "raw": True,          # don't expand $... inside the rc values
        "masked": False,      # multi-line file content can't be masked
        "protected": protected,
    }

    # Try to create first. If it already exists, update in place. GitLab signals "exists" as
    # either 409 or 400 with "has already been taken" (varies by version), so handle both.
    status, body = _api_request("POST", base_url, token, payload)
    if status == 201:
        click.echo(f"  created: {key}")
        return
    already_exists = status == 409 or (status == 400 and "has already been taken" in str(body))
    if already_exists:
        status, body = _api_request("PUT", f"{base_url}/{key}", token, payload)
        if status == 200:
            click.echo(f"  updated: {key}")
        else:
            click.echo(f"  FAILED to update {key}: {status} {body}", err=True)
        return
    click.echo(f"  FAILED to create {key}: {status} {body}", err=True)


def run(directory="devops/operationsdo", target="production", protected=True, dry_run=False):
    """Upsert every ``*.operationsdorc`` under ``directory`` as a GitLab File variable."""
    base = Path(directory)
    # *.operationsdorc naturally excludes *.operationsdorc.example and *.operationsdorc.bak.* .
    files = sorted(p for p in base.glob("*.operationsdorc") if p.is_file())
    if not files:
        raise click.UsageError(f"No *.operationsdorc files found in {base}")

    click.echo(f"Uploading {len(files)} rc file(s) from {base} as GitLab File variables...")
    for path in files:
        try:
            cfg = load_config(path, target)
        except click.UsageError as e:
            click.echo(f"  SKIP {path.name}: {e}", err=True)
            continue

        # GitLab access: this rc's GITLAB_TOKEN, or operations.do with its own key.
        token = resolve(cfg, required=False)
        repo = cfg.get("GITLAB_REPO_URL")
        if not token or not repo:
            click.echo(
                f"  SKIP {path.name}: no GitLab access (OPERATIONS_API_KEY + OPERATIONS_CLIENT_ID, "
                "or GITLAB_TOKEN) or no GITLAB_REPO_URL", err=True
            )
            continue

        project_id = _project_api_id(repo)
        key = _var_name(path)
        value = path.read_text()
        click.echo(f"{path.name} -> {key} @ {repo}")
        _upsert_file_var(token, project_id, key, value, protected=protected, dry_run=dry_run)

    click.echo("\nDone.")
