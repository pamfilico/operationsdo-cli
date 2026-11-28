"""Protect the deploy branch on GitLab so protected CI/CD variables resolve.

Why this exists
---------------
``operationsdo gitlab upsert-var`` uploads the whole ``.operationsdorc`` as a **protected** File
variable — correct, because that file carries the droplet password, the SSH
deploy key and every production secret, and an unprotected variable is readable
by a pipeline on any branch, including one from a fork.

But "protected" means *available only to protected branches and tags*. If the
branch the deploy job runs on is not itself protected, GitLab silently omits the
variable: ``$DOCSAPP_OPERATIONSDORC`` expands to an empty string and the job
dies reading a file at path "". Nothing in the pipeline says why, and the
variable looks correctly configured in the UI.

That mismatch is the single most common reason a freshly wired deploy job never
runs, so closing it belongs in the CLI next to the command that creates the
variable — not in a one-off curl someone has to remember.

    operationsdo -c <rc> -t production protect-branch            # protects GITLAB_BRANCH
    operationsdo -c <rc> -t production protect-branch --check    # report only, change nothing
"""

from __future__ import annotations

import urllib.parse

import click

from operations.commands.ci_vars import GITLAB_API, _api_request
from operations.gitlab_access import resolve
from operations.commands.upsert_var import _project_api_id

#: GitLab access: the rc's GITLAB_TOKEN, or operations.do (gitlab_access.resolve).
REQUIRED_KEYS = ["GITLAB_REPO_URL"]

#: GitLab access levels. 40 = Maintainer, the usual gate for pushing/merging to a
#: deploy branch; 0 = No one.
MAINTAINER = 40


def _protected_branches(token: str, project_id: str) -> list[dict]:
    status, body = _api_request("GET", f"{GITLAB_API}/projects/{project_id}/protected_branches", token)
    if status != 200 or not isinstance(body, list):
        raise click.ClickException(f"Could not list protected branches: {status} {body}")
    return body


def run(config: dict, branch: str | None = None, check: bool = False, dry_run: bool = False):
    missing = [k for k in REQUIRED_KEYS if not config.get(k)]
    if missing:
        raise click.ClickException(f"Missing from the rc: {', '.join(missing)}")

    token = resolve(config)
    project_id = _project_api_id(config["GITLAB_REPO_URL"])
    branch = branch or config.get("GITLAB_BRANCH") or "main"
    project_label = urllib.parse.unquote(project_id)

    existing = _protected_branches(token, project_id)
    names = [b.get("name") for b in existing]
    click.echo(f"Project:            {project_label}")
    click.echo(f"Deploy branch:      {branch}")
    click.echo(f"Protected branches: {names or '(none)'}")

    if branch in names:
        click.echo(f"'{branch}' is already protected — protected CI/CD variables resolve on it.")
        return

    click.echo(
        f"'{branch}' is NOT protected. A protected CI/CD variable (e.g. the rc uploaded by "
        "`operationsdo gitlab upsert-var`) expands to an EMPTY STRING in jobs on this branch."
    )

    if check:
        click.echo("--check: reporting only, nothing changed.")
        raise SystemExit(1)
    if dry_run:
        click.echo(f"[dry-run] would protect '{branch}' (push/merge: Maintainer)")
        return

    status, body = _api_request(
        "POST",
        f"{GITLAB_API}/projects/{project_id}/protected_branches",
        token,
        {
            "name": branch,
            "push_access_level": MAINTAINER,
            "merge_access_level": MAINTAINER,
            # Force-push stays off: a protected deploy branch that can be
            # force-pushed is protected in name only.
            "allow_force_push": False,
        },
    )
    if status not in (200, 201):
        raise click.ClickException(f"Failed to protect '{branch}': {status} {body}")
    click.echo(f"Protected '{branch}' (push/merge: Maintainer, force-push disabled).")
