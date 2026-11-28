"""Compare each upserted *.operationsdorc File variable against the local file (drift check).

Symmetric with ``upsert-var``: for every ``devops/operationsdo/*.operationsdorc`` it computes the
same project id + variable name, then asks the operations.do backend (``POST /sdk/env/compare``) to fetch that
GitLab File variable and diff it against the local file contents. The backend has no GitLab creds of
its own, so the rc's ``GITLAB_TOKEN`` is passed through; the backend endpoint is reached with the
rc's ``OPERATIONS_API_URL`` / ``OPERATIONS_API_KEY``.

An rc WITHOUT ``GITLAB_TOKEN`` (its client bound to a GitLab connector in operations.do)
fetches the variable through operations.do's GitLab proxy instead and diffs it here — no
GitLab token leaves anything.
"""

import difflib
import urllib.parse

from pathlib import Path

import click

from operations.config import load_config
from operations.api_client import OpsApiClient
from operations.commands.ci_vars import GITLAB_API, _api_request
from operations.commands.upsert_var import _project_api_id, _var_name
from operations.gitlab_access import resolve


def _compare_via_proxy(cfg: dict, path: Path) -> dict:
    """Same answer shape as POST /sdk/env/compare, computed locally from the proxied variable."""
    access = resolve(cfg)
    key = _var_name(path)
    status, body = _api_request(
        "GET", f"{GITLAB_API}/projects/{access.project('_')}/variables/{urllib.parse.quote(key)}",
        access)
    local = path.read_text()
    if status == 404:
        return {"var_name": key, "remote_present": False}
    if status != 200:
        raise click.ClickException(f"GitLab via operations.do answered {status}: {body}")
    remote = body.get("value") or ""
    drift = remote.rstrip("\n") != local.rstrip("\n")
    diff = "".join(difflib.unified_diff(remote.splitlines(True), local.splitlines(True),
                                        "gitlab", "local")) if drift else ""
    return {"var_name": key, "remote_present": True, "drift": drift, "diff": diff,
            "local_lines": len(local.splitlines()), "remote_lines": len(remote.splitlines())}


def run(directory="devops/operationsdo", target="production"):
    """Return True if ANY rc file drifts from its uploaded GitLab File variable."""
    base = Path(directory)
    files = sorted(p for p in base.glob("*.operationsdorc") if p.is_file())
    if not files:
        raise click.UsageError(f"No *.operationsdorc files found in {base}")

    any_drift = False
    for path in files:
        cfg = load_config(path, target)
        token = cfg.get("GITLAB_TOKEN")
        repo = cfg.get("GITLAB_REPO_URL")
        api_url = cfg.get("OPERATIONS_API_URL")
        api_key = cfg.get("OPERATIONS_API_KEY")
        if not token and resolve(cfg, required=False) is not None:
            data = _compare_via_proxy(cfg, path)
            any_drift |= _report(path, data)
            continue
        if not token or not repo:
            click.echo(f"  SKIP {path.name}: missing GITLAB_TOKEN or GITLAB_REPO_URL", err=True)
            continue
        if not api_url or not api_key:
            click.echo(
                f"  SKIP {path.name}: OPERATIONS_API_URL / OPERATIONS_API_KEY required "
                "(the compare runs through the operations.do backend)", err=True,
            )
            continue

        client = OpsApiClient(api_url, api_key)
        data = client.sdk.env.compare({
            "project_id": _project_api_id(repo),
            "var_name": _var_name(path),
            "gitlab_token": token,
            "local": path.read_text(),
        })

        any_drift |= _report(path, data)

    return any_drift


def _report(path: Path, data: dict) -> bool:
    """Print one rc's result; True when it drifts or is missing."""
    key = data.get("var_name", _var_name(path))
    if not data.get("remote_present"):
        click.echo(f"✗ {path.name} ({key}): NOT on GitLab — never upserted")
        return True
    if data.get("drift"):
        click.echo(
            f"✗ {path.name} ({key}): DRIFT — local differs from GitLab "
            f"(local {data.get('local_lines')} lines vs remote {data.get('remote_lines')})"
        )
        if data.get("diff"):
            click.echo(data["diff"])
        return True
    click.echo(f"✓ {path.name} ({key}): in sync ({data.get('remote_lines')} lines)")
    return False
