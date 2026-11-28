"""Where a command gets GitLab access: the rc's GITLAB_TOKEN, or — without one — operations.do.

Every command that talks to GitLab used to read `GITLAB_TOKEN` from the rc: one
account-wide personal token copied into every repo's rc. operations.do now holds it
(a *connector*, bound to the client), so an rc does not need it at all:

* **API calls** (ci-vars, runner, protect-branch, schedule-security, mask-vars,
  rotate-env, upsert-var, compare-var) go to operations.do's GitLab proxy —
  `/api/v1/gitlab/clients/<client>/api/v4/<same path>` — with the rc's own
  `OPERATIONS_API_KEY`. The request is the same GitLab request; only the base URL and
  the header change, so `resolve()` returns both and `ci_vars._api_request` swaps them.
* **Credentials that must sit on a machine** (the droplet's `docker login` and
  `git clone`, a local `build-push`) are GitLab *deploy tokens* minted by
  operations.do: one project, only the scopes asked for, an expiry, rotated on each
  mint. `machine_credential()` returns one.

An rc that still has `GITLAB_TOKEN` keeps working exactly as before — that path is
tried first, so nothing changes for a repo until its token is removed.

GitLab identity can differ from the rc's other operations.do identity. Three optional
keys override, each falling back to the general one:

* `OPERATIONS_GITLAB_CLIENT`  — the client whose binding names the project (else OPERATIONS_CLIENT_ID)
* `OPERATIONS_GITLAB_API_KEY` — a key scoped to that client (else OPERATIONS_API_KEY)
* `OPERATIONS_GITLAB_API_URL` — where that operations.do is (else OPERATIONS_API_URL)

That is what lets a monorepo's per-app rc reach the monorepo's project through the suite
client, while the app's standalone repo keeps its own client and binding.
"""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

import click
import requests

GITLAB_API = "https://gitlab.com/api/v4"
DEFAULT_OPS_API = "https://api.operations.do/api/v1"
CLIENT_KEYS = ("OPERATIONS_CLIENT_ID", "OPERATIONS_CLIENT")

#: What each machine credential is for. One live token per (purpose, client):
#: minting again revokes the previous one, so a leaked one dies at the next use.
PURPOSES = {
    # the droplet: git clone/fetch + docker pull. Long enough to outlive a quiet
    # month between deploys; rotated by every deploy anyway.
    "droplet": (("read_repository", "read_registry"), 90),
    # a local or CI build pushing images.
    "build": (("read_registry", "write_registry"), 1),
    # `operationsdo check-repo` / preflight reachability probes.
    "check": (("read_repository",), 1),
}


@dataclass
class GitlabAccess:
    """A GitLab API base URL plus the headers that authenticate against it."""

    base: str
    headers: dict
    via_ops: bool

    def url(self, url: str) -> str:
        """Re-point a `https://gitlab.com/api/v4/...` URL at this access's base."""
        if url.startswith(GITLAB_API):
            return self.base + url[len(GITLAB_API):]
        return url

    def project(self, project_id: str) -> str:
        """The project segment to use: via ops, `_` always means the bound project."""
        return "_" if self.via_ops else project_id


@dataclass
class Credential:
    """A secret for a remote machine. `username` is None for a legacy personal token,
    in which case the caller keeps the user it always used (oauth2 / GITLAB_REGISTRY_USER)."""

    username: str | None
    password: str
    via_ops: bool


def _ops_base(config: dict) -> str:
    raw = (config.get("OPERATIONS_GITLAB_API_URL") or config.get("OPERATIONS_API_URL")
           or DEFAULT_OPS_API).rstrip("/")
    return raw.removesuffix("/api/v1") + "/api/v1"


def _key(config: dict) -> str:
    return (config.get("OPERATIONS_GITLAB_API_KEY") or config.get("OPERATIONS_API_KEY") or "").strip()


def _client(config: dict) -> str | None:
    for key in ("OPERATIONS_GITLAB_CLIENT",) + CLIENT_KEYS:
        value = (config.get(key) or "").strip()
        if value:
            return value
    return None


def has_access(config: dict) -> bool:
    return bool(config.get("GITLAB_TOKEN")) or bool(_key(config) and _client(config))


def resolve(config: dict, *, required: bool = True) -> GitlabAccess | None:
    """GitLab API access for this rc: its own token if it has one, else operations.do."""
    token = (config.get("GITLAB_TOKEN") or "").strip()
    if token:
        return GitlabAccess(GITLAB_API, {"PRIVATE-TOKEN": token}, via_ops=False)
    key = _key(config)
    client = _client(config)
    if key and client:
        return GitlabAccess(
            f"{_ops_base(config)}/gitlab/clients/{quote(client, safe='')}/api/v4",
            {"X-API-Key": key},
            via_ops=True,
        )
    if required:
        raise click.ClickException(
            "No GitLab access. The rc needs either OPERATIONS_API_KEY + OPERATIONS_CLIENT_ID "
            "(the client bound to a GitLab connector in operations.do — `operationsdo gitlab status`) "
            "or a legacy GITLAB_TOKEN."
        )
    return None


_minted: dict[tuple, Credential] = {}


def machine_credential(config: dict, purpose: str) -> Credential:
    """A secret to put on a machine. Minted once per process and purpose, then reused —
    `deploy` asks twice (git, then docker) and must not revoke its own first token."""
    token = (config.get("GITLAB_TOKEN") or "").strip()
    if token:
        return Credential(None, token, via_ops=False)
    access = resolve(config)  # raises the explanatory error when there is no route
    client = _client(config)
    cache_key = (access.base, purpose)
    if cache_key in _minted:
        return _minted[cache_key]
    scopes, days = PURPOSES[purpose]
    try:
        resp = requests.post(
            f"{_ops_base(config)}/gitlab/clients/{quote(client, safe='')}/deploy-tokens",
            headers={**access.headers, "Content-Type": "application/json"},
            json={"purpose": purpose, "scopes": list(scopes), "expires_in_days": days},
            timeout=60,
        )
    except requests.RequestException as exc:
        raise click.ClickException(f"Could not reach operations.do for a deploy token: {exc}")
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if resp.status_code >= 400 or body.get("error"):
        raise click.ClickException(
            f"operations.do refused a {purpose} deploy token ({resp.status_code}): "
            f"{body.get('ui_message') or resp.text[:200]}")
    data = body["data"]
    cred = Credential(data["username"], data["token"], via_ops=True)
    _minted[cache_key] = cred
    return cred


def git_url(repo_url: str, cred: Credential | None) -> str:
    """`https://gitlab.com/x.git` with the credential in it, for a clone/fetch."""
    if not cred or "://" not in repo_url:
        return repo_url
    scheme, rest = repo_url.split("://", 1)
    user = cred.username or "oauth2"
    return f"{scheme}://{quote(user, safe='')}:{cred.password}@{rest}"
