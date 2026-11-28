"""Push .operationsdorc variables to GitLab CI/CD project variables."""

import json
import urllib.request
import urllib.error

import click

from operations.config import LOCAL_ONLY_KEYS, flatten_to_env
from operations.gitlab_access import GitlabAccess, resolve

GITLAB_API = "https://gitlab.com/api/v4"
PROJECT_ID = "pamfilico%2Foperationsdo"

#: GitLab access comes from gitlab_access.resolve(): GITLAB_TOKEN, or operations.do.
REQUIRED_KEYS: list[str] = []
DOWNLOAD_REQUIRED_KEYS = ["GITLAB_TOKEN"]


def _api_request(method, url, token, data=None):
    """Make a GitLab API request using urllib.

    ``token`` is either a personal token (the legacy rc ``GITLAB_TOKEN``) or a
    ``gitlab_access.GitlabAccess`` — in which case the same GitLab request goes to
    operations.do's proxy with the rc's operations.do key, and no GitLab token is
    needed at all.
    """
    headers = {"PRIVATE-TOKEN": token}
    if isinstance(token, GitlabAccess):
        url = token.url(url)
        headers = dict(token.headers)
    body = None
    if data is not None:
        body = json.dumps(data).encode("utf-8")
    req = urllib.request.Request(url, data=body, method=method)
    for name, value in headers.items():
        req.add_header(name, value)
    if body is not None:
        req.add_header("Content-Type", "application/json")
    def _decode(raw, status):
        """A successful response is not always JSON.

        DELETE /runners/:id answers 204 with an EMPTY body. Parsing that
        unconditionally raised JSONDecodeError *after* the delete had already
        succeeded, so `runner remove` deleted the runner and then died with a
        stack trace — leaving the operator unsure whether it had worked.
        """
        raw = (raw or b"").strip()
        if not raw:
            return {}
        try:
            return json.loads(raw.decode())
        except ValueError:
            return {"_raw": raw.decode("utf-8", "replace")[:500], "_status": status}

    try:
        with urllib.request.urlopen(req) as resp:
            return resp.status, _decode(resp.read(), resp.status)
    except urllib.error.HTTPError as e:
        return e.code, _decode(e.read() if e.fp else b"", e.code)


def _upsert_variable(token, key, value, dry_run=False):
    """Create or update a single GitLab CI/CD variable."""
    project = token.project(PROJECT_ID) if isinstance(token, GitlabAccess) else PROJECT_ID
    base_url = f"{GITLAB_API}/projects/{project}/variables"

    if dry_run:
        masked_val = value[:4] + "..." if len(value) > 8 else "***"
        click.echo(f"  [dry-run] {key}={masked_val}")
        return

    payload = {
        "key": key,
        "value": value,
        "protected": False,
        "masked": False,
        "variable_type": "env_var",
    }

    # Try to create first
    status, body = _api_request("POST", base_url, token, payload)

    if status == 201:
        click.echo(f"  created: {key}")
        return

    if status == 409:
        # Already exists — update
        status, body = _api_request(
            "PUT", f"{base_url}/{key}", token, payload
        )
        if status == 200:
            click.echo(f"  updated: {key}")
        else:
            click.echo(f"  FAILED to update {key}: {status} {body}", err=True)
        return

    click.echo(f"  FAILED to create {key}: {status} {body}", err=True)


def run(config, dry_run=False):
    """Push all config variables to GitLab CI/CD."""
    token = resolve(config)

    # Build the list of dotenv keys (non-local keys for .env.do reconstruction)
    dotenv_keys = sorted(
        k for k in config if k not in LOCAL_ONLY_KEYS
    )

    click.echo(f"Pushing {len(config)} variables to GitLab CI/CD...")

    # Push all config vars (including LOCAL_ONLY_KEYS — CI needs them)
    for key in sorted(config):
        _upsert_variable(token, key, config[key], dry_run=dry_run)

    # Push the DOTENV_KEYS meta-variable
    dotenv_keys_value = " ".join(dotenv_keys)
    _upsert_variable(token, "DOTENV_KEYS", dotenv_keys_value, dry_run=dry_run)

    click.echo(f"\nDone. {len(config) + 1} variables pushed (including DOTENV_KEYS).")


def download(token):
    """Download all CI/CD variables from GitLab and return as a dict.

    Parameters
    ----------
    token : str
        GitLab personal access token with api scope.

    Returns
    -------
    dict[str, str]
        Mapping of variable key to value.
    """
    url = f"{GITLAB_API}/projects/{PROJECT_ID}/variables?per_page=100"
    status, body = _api_request("GET", url, token)
    if status != 200:
        raise click.ClickException(f"Failed to fetch CI/CD variables: HTTP {status}")
    if not isinstance(body, list):
        raise click.ClickException(f"Unexpected response format: {type(body)}")
    return {v["key"]: v["value"] for v in body}
