"""The operations.do API from an rc: base URL, credential, client, and the envelope.

Shared by ``operationsdo gitlab …`` and ``operationsdo gitlab runner …``. Everything GitLab-related the CLI does
goes through here: operations.do holds the GitLab token, the rc holds only its own
operations.do key and the client it belongs to.
"""

from __future__ import annotations

import os

import functools
from urllib.parse import quote

import click
from operationsdo_sdk import OperationsdoApiClient, OperationsError

DEFAULT_API = "https://api.operations.do/api/v1"

CLIENT_ID_KEYS = ("OPERATIONS_GITLAB_CLIENT", "OPERATIONS_CLIENT_ID", "OPERATIONS_CLIENT")
#: OPERATIONS_GITLAB_API_KEY first in both: in the operations.do repo it is the account-wide
#: gitlab:write key; in an app rc it is a key scoped to OPERATIONS_GITLAB_CLIENT.
ACCOUNT_KEYS = ("OPERATIONS_GITLAB_API_KEY", "OPERATIONS_API_KEY")
CLIENT_KEYS = ("OPERATIONS_GITLAB_API_KEY", "OPERATIONS_API_KEY")


def seg(value) -> str:
    return quote(str(value), safe="")


class Api:
    """One operations.do base URL + one credential, speaking the standard envelope.

    The HTTP itself is the SDK's (``operationsdo_sdk``): this class only keeps the CLI's calling
    convention (``body=``) and turns SDK errors into ``click.ClickException`` with the messages
    the CLI always printed. One attempt, no retries — a CLI command that POSTs must not repeat it.
    """

    def __init__(self, base: str, token: str):
        self.base = base
        #: For RAW calls through the GitLab proxy (gitlab_pages, gitlab_access): those return
        #: GitLab's own JSON, not the operations.do envelope, so they don't go through the SDK.
        self.headers = {
            ("X-API-Key" if token.startswith("ops_") else "SAAS-TOKEN"): token,
            "Content-Type": "application/json",
        }
        self._sdk = OperationsdoApiClient(base.removesuffix("/api/v1"), token, timeout=90, retries=1)
        #: The client commands address by default (set from --client / the rc).
        self.client_id: str | None = None
        self._sdk_for: str | None = None

    def _click_error(self, exc: OperationsError) -> click.ClickException:
        if exc.status_code is None:
            return click.ClickException(f"Could not reach operations.do at {self.base}: {exc.message}")
        message = exc.message
        if exc.status_code == 401:
            message += " — check OPERATIONS_API_KEY in the rc, or pass --token."
        return click.ClickException(f"operations.do ({exc.status_code}): {message}")

    @property
    def sdk(self):
        """The SDK for this credential and ``client_id``, with its errors as ``ClickException``.

        Commands call named methods here (``api.sdk.gitlab.variables.list()``) instead of building
        operations.do paths themselves.
        """
        key = self.client_id
        if self._sdk_for != key:
            self._sdk.client_id = key
            for ns in ("gitlab", "dns", "do"):
                _set_default_client(getattr(self._sdk, ns, None), key)
            self._sdk_for = key
        return _ClickErrors(self._sdk, self)

    def call(self, method: str, path: str, *, params: dict | None = None,
             body: dict | None = None):
        try:
            return self._sdk.request(method, path, json_body=body, params=params)
        except OperationsError as exc:
            raise self._click_error(exc)

    def get(self, path, **kw):
        return self.call("GET", path, **kw)

    def post(self, path, body=None, **kw):
        return self.call("POST", path, body=body or {}, **kw)

    def put(self, path, body=None, **kw):
        return self.call("PUT", path, body=body or {}, **kw)

    def delete(self, path, **kw):
        return self.call("DELETE", path, **kw)


_PLAIN = (str, bytes, int, float, bool, type(None), dict, list, tuple)


def _set_default_client(namespace, client_id) -> None:
    """Point a namespace (and its families) at ``client_id`` — they each keep their own default."""
    if namespace is None:
        return
    for obj in [namespace, *vars(namespace).values()]:
        if hasattr(obj, "_default_client"):
            obj._default_client = client_id


class _ClickErrors:
    """A view of the SDK whose methods raise the CLI's ``ClickException`` instead of SDK errors."""

    def __init__(self, target, api: "Api"):
        self._target = target
        self._api = api

    def __getattr__(self, name):
        value = getattr(self._target, name)
        if isinstance(value, _PLAIN):
            return value
        if callable(value):
            @functools.wraps(value)
            def call(*args, **kwargs):
                try:
                    return value(*args, **kwargs)
                except OperationsError as exc:
                    raise self._api._click_error(exc) from None
            return call
        return _ClickErrors(value, self._api)


def api_base(config: dict, override: str | None = None) -> str:
    raw = (override or config.get("OPERATIONS_GITLAB_API_URL") or config.get("OPERATIONS_API_URL")
           or DEFAULT_API).rstrip("/")
    return raw.removesuffix("/api/v1") + "/api/v1"


def announce(base: str) -> None:
    host = base.removesuffix("/api/v1")
    local = "localhost" in host or "127.0.0.1" in host
    click.echo(click.style(f"target: {host}" + ("  (LOCAL backend)" if local else ""),
                           fg="yellow" if local else "cyan"), err=True)


def api_for(config: dict, token: str | None = None, api_url: str | None = None, *,
            account: bool = False, quiet: bool = False) -> Api:
    """An ``Api`` for this rc: ``--token`` first, else the rc's operations.do key, else the
    temporary key ``operationsdo admin token`` put in OPERATIONS_ADMIN_TOKEN."""
    base = api_base(config, api_url)
    if not quiet:
        announce(base)
    chosen = token
    if not chosen:
        for key in (ACCOUNT_KEYS if account else CLIENT_KEYS):
            if (config.get(key) or "").strip():
                chosen = config[key].strip()
                break
    if not chosen:
        # `operationsdo admin token -- operationsdo …` hands its short-lived `*` key over in the
        # environment; an rc key, when there is one, still wins.
        chosen = (os.environ.get("OPERATIONS_ADMIN_TOKEN") or "").strip() or None
    if not chosen:
        need = "gitlab:write (OPERATIONS_GITLAB_API_KEY)" if account else "OPERATIONS_API_KEY"
        raise click.ClickException(f"No operations.do credential — put {need} in the rc, "
                                   "or pass --token.")
    return Api(base, chosen)


def client_ref(config: dict, explicit: str | None = None) -> str:
    """The client slug/id the rc speaks for, or ``--client``."""
    if explicit:
        return explicit
    for key in CLIENT_ID_KEYS:
        if (config.get(key) or "").strip():
            return config[key].strip()
    raise click.ClickException("No client given and the rc has no OPERATIONS_CLIENT_ID. "
                               "Pass --client <slug>.")
