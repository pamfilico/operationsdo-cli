"""Download GitLab CI/CD variables and reconstruct .operationsdorc."""

import json
import os
import urllib.request
import urllib.error
from pathlib import Path

import click

from operations.config import LOCAL_ONLY_KEYS

GITLAB_API = "https://gitlab.com/api/v4"
PROJECT_ID = "pamfilico%2Foperationsdo"


def _fetch_variables(token):
    """Fetch all CI/CD variables from GitLab."""
    url = f"{GITLAB_API}/projects/{PROJECT_ID}/variables?per_page=100"
    req = urllib.request.Request(url, method="GET")
    req.add_header("PRIVATE-TOKEN", token)
    try:
        with urllib.request.urlopen(req) as resp:
            return json.loads(resp.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode() if e.fp else ""
        raise click.ClickException(f"GitLab API error ({e.code}): {body[:200]}")


def download(token, output_path=None, dry_run=False):
    """Download CI/CD variables and write .operationsdorc.

    Parameters
    ----------
    token : str
        GitLab personal access token with api scope.
    output_path : Path | None
        Where to write the file. Defaults to CWD/.operationsdorc.
    dry_run : bool
        If True, print what would be written without writing.
    """
    output_path = output_path or Path.cwd() / ".operationsdorc"

    click.echo("Fetching variables from GitLab CI/CD...")
    variables = _fetch_variables(token)

    if not variables:
        raise click.ClickException("No variables found in GitLab CI/CD project.")

    # Build a dict of key -> value
    var_dict = {}
    for v in variables:
        var_dict[v["key"]] = v["value"]

    # Determine which keys go in DOTENV_KEYS (for .env.do reconstruction)
    dotenv_keys_raw = var_dict.pop("DOTENV_KEYS", "")

    # Separate into DEFAULT section (local-only) and production section (all)
    default_keys = {}
    production_keys = {}
    for key, value in sorted(var_dict.items()):
        if key in LOCAL_ONLY_KEYS:
            default_keys[key] = value
        else:
            production_keys[key] = value

    # Build .operationsdorc content
    lines = ["[DEFAULT]"]
    for key, value in sorted(default_keys.items()):
        lines.append(f"{key}={value}")
    lines.append("")
    lines.append("[production]")
    for key, value in sorted(production_keys.items()):
        lines.append(f"{key}={value}")
    lines.append("")

    content = "\n".join(lines)

    if dry_run:
        click.echo(f"[dry-run] Would write {output_path}:")
        click.echo(content)
        return

    output_path.write_text(content)
    click.echo(f"Written {len(var_dict)} variables to {output_path}")
    click.echo(f"  DEFAULT section: {len(default_keys)} keys (local-only)")
    click.echo(f"  production section: {len(production_keys)} keys")
