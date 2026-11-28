"""HTTP client for operations.do SDK endpoints — a thin adapter over ``operationsdo_sdk``.

The HTTP is the SDK's. This keeps the interface the CLI's modules use (``get``/``post``/``delete``
with ``json_body``) and its behaviour: one attempt, no retries, ``click.ClickException`` on any
error, and the per-request timing log when timing is on.
"""

import click
from operationsdo_sdk import OperationsdoApiClient, OperationsError

from operations.deploy_timing import enabled as timing_enabled, event as timing_event


class OpsApiClient:
    """Thin wrapper around the /api/v1/sdk/* endpoints."""

    def __init__(self, base_url: str, api_key: str, *, timing: bool = False):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self._timing = timing or timing_enabled()
        self._sdk = OperationsdoApiClient(
            self.base_url, api_key, timeout=600, retries=1,
            extra_headers={"X-Ops-Timing": "1"} if self._timing else None,
            on_response=self._log_request if self._timing else None,
        )

    def _call(self, method: str, path: str, *, params: dict | None = None,
              json_body: dict | None = None):
        try:
            return self._sdk.request(method, path, params=params, json_body=json_body)
        except OperationsError as exc:
            raise self._click_error(exc) from None

    def _click_error(self, exc: OperationsError) -> click.ClickException:
        if exc.status_code is None:
            return click.ClickException(f"Could not reach operations.do at {self.base_url}: {exc.message}")
        return click.ClickException(f"API error ({exc.status_code}): {exc.message}")

    @property
    def sdk(self):
        """The SDK (``client.sdk.machines.list()``), with its errors as ``ClickException``."""
        from operations.ops_api import _ClickErrors
        return _ClickErrors(self._sdk, self)

    def get(self, path: str, params: dict | None = None) -> dict:
        return self._call("GET", path, params=params)

    def post(self, path: str, json_body: dict | None = None) -> dict:
        return self._call("POST", path, json_body=json_body or {})

    def delete(self, path: str, json_body: dict | None = None) -> dict:
        return self._call("DELETE", path, json_body=json_body)

    def _log_request(self, method: str, path: str, status: int, elapsed_ms: float) -> None:
        timing_event(
            "ops_api_request",
            "request_complete",
            method=method,
            path=path,
            status=status,
            elapsed_ms=elapsed_ms,
        )
