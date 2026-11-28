"""HTTP client for the DigitalOcean v2 API.

Companion to :class:`~operations.api_client.OpsApiClient`. That one talks to the
operations.do SDK (``/api/v1/sdk/*``), which fronts droplets and DNS. Some
resources have no SDK endpoint — App Platform and managed databases among them —
and those are the last things ``operationsdo`` used to shell out to ``doctl`` for.

``doctl`` is itself only a client for this API, so rather than depend on an
external binary (and on whoever ran ``doctl auth init`` on that machine), the
commands that need those resources use this client directly. That keeps every
`operationsdo` command self-contained, scriptable from CI, and authenticated from the same
``.operationsdorc`` as everything else.

Token resolution (2026-11-27: the rc no longer carries a DigitalOcean token — operations.do holds
the account's token, and these commands move onto ``operationsdo.do.*`` in the SDK):

1. ``DIGITALOCEAN_ACCESS_TOKEN`` in the process environment
2. the token ``doctl`` already stored (``doctl auth init``)

Only the manual, account-wide ``do …`` commands still come here. Nothing a CI pipeline runs does.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Any

import click
import requests

DO_API_BASE = "https://api.digitalocean.com/v2"

#: rc / environment keys checked for a DigitalOcean personal access token.
#: Read from the ENVIRONMENT only — never from the rc.
TOKEN_KEYS = ("DIGITALOCEAN_ACCESS_TOKEN",)


def _doctl_config_path() -> Path:
    """Where ``doctl`` keeps its config on this platform."""
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "doctl" / "config.yaml"
    return Path(
        os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")
    ) / "doctl" / "config.yaml"


def _token_from_doctl() -> str | None:
    """Read ``access-token`` out of doctl's config without a YAML dependency.

    The file is small and the key is a plain top-level scalar, so a line match is
    enough — and avoids adding PyYAML to this package for one optional lookup.
    """
    path = _doctl_config_path()
    try:
        for line in path.read_text(encoding="utf-8").splitlines():
            match = re.match(r"^\s*access-token\s*:\s*(\S+)\s*$", line)
            if match:
                return match.group(1).strip().strip('"').strip("'")
    except OSError:
        return None
    return None


def resolve_token(config: dict[str, str] | None = None) -> str:
    """Return a DigitalOcean API token, or raise a ``ClickException`` explaining how to set one."""
    # ``config`` is accepted for callers that still pass it, and deliberately ignored: a
    # DigitalOcean token in an rc is exactly what was removed fleet-wide.
    for key in TOKEN_KEYS:
        value = (os.environ.get(key) or "").strip()
        if value:
            return value
    from_doctl = _token_from_doctl()
    if from_doctl:
        return from_doctl
    raise click.ClickException(
        "No DigitalOcean credential. This account-wide command reads `doctl`'s login "
        "(run `doctl auth init`) or DIGITALOCEAN_ACCESS_TOKEN in the environment. "
        "The .operationsdorc does not carry a DigitalOcean token any more."
    )


class DigitalOceanClient:
    """Thin, paginating wrapper around ``https://api.digitalocean.com/v2``."""

    def __init__(self, token: str, *, timeout: int = 30):
        """Bind a bearer token to a session reused across every call.

        ``timeout`` applies per request; App Platform spec reads are the slowest
        thing here and comfortably fit the default.
        """
        self.timeout = timeout
        self._session = requests.Session()
        self._session.headers.update(
            {
                "Authorization": f"Bearer {token}",
                "Content-Type": "application/json",
            }
        )

    # ── plumbing ────────────────────────────────────────────────────────────────
    def _url(self, path: str) -> str:
        """Join a leading-slash-optional path onto the API base."""
        return f"{DO_API_BASE}/{path.lstrip('/')}"

    def _handle(self, resp: requests.Response) -> dict[str, Any]:
        """Return the decoded body, or raise ``ClickException`` on an API error.

        Empty bodies (204, and DELETE generally) become ``{}`` so callers never
        have to special-case them.
        """
        if resp.status_code == 204 or not resp.content:
            return {}
        try:
            body = resp.json()
        except ValueError:
            raise click.ClickException(
                f"Non-JSON response from DigitalOcean ({resp.status_code}): {resp.text[:200]}"
            )
        if resp.status_code >= 400:
            # DO returns {"id": "...", "message": "..."} on error. Surface the
            # message verbatim — e.g. "Record is managed by an App on this
            # account, and cannot be deleted", which is actionable as written.
            message = body.get("message") or resp.text[:200]
            raise click.ClickException(f"DigitalOcean API error ({resp.status_code}): {message}")
        return body

    def get(self, path: str, params: dict | None = None) -> dict[str, Any]:
        """GET a resource. Use :meth:`paginate` for list endpoints."""
        return self._handle(self._session.get(self._url(path), params=params, timeout=self.timeout))

    def post(self, path: str, json_body: dict | None = None) -> dict[str, Any]:
        """POST a JSON body (create / action endpoints)."""
        return self._handle(
            self._session.post(self._url(path), json=json_body or {}, timeout=self.timeout)
        )

    def put(self, path: str, json_body: dict | None = None) -> dict[str, Any]:
        """PUT a JSON body.

        DigitalOcean PUTs are **replacements**, not merges — an app spec or a
        database firewall rule set is overwritten wholesale. Always read, modify,
        then write back.
        """
        return self._handle(
            self._session.put(self._url(path), json=json_body or {}, timeout=self.timeout)
        )

    def delete(self, path: str) -> dict[str, Any]:
        """DELETE a resource. Returns ``{}`` — DigitalOcean sends no body."""
        return self._handle(self._session.delete(self._url(path), timeout=self.timeout))

    def paginate(self, path: str, key: str, params: dict | None = None) -> list[dict]:
        """Collect every page of a list endpoint into one list.

        ``key`` is the collection name in the response body (``apps``,
        ``databases``, ``domain_records``, …). DigitalOcean caps ``per_page`` at
        200 and signals more pages via ``links.pages.next``.
        """
        items: list[dict] = []
        query = dict(params or {})
        query.setdefault("per_page", 200)
        page = 1
        while True:
            query["page"] = page
            body = self.get(path, params=query)
            items.extend(body.get(key, []) or [])
            next_link = ((body.get("links") or {}).get("pages") or {}).get("next")
            if not next_link:
                return items
            page += 1


def client_from_ctx(ctx) -> DigitalOceanClient:
    """Build a client from the loaded ``.operationsdorc`` in a Click context.

    Config is optional here: unlike the SSH commands, the DigitalOcean commands
    are account-scoped rather than droplet-scoped, so they still work from a
    directory with no rc as long as a token is discoverable.
    """
    config = ctx.obj.get("config") or {}
    return DigitalOceanClient(resolve_token(config))
