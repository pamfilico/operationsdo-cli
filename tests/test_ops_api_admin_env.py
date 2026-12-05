"""`operationsdo admin token -- operationsdo …`: the inner command finds the temporary key in the
environment (OPERATIONS_ADMIN_TOKEN) when its rc has none; an rc key still wins."""
from __future__ import annotations

import click
import pytest

from operations.ops_api import api_for



def test_admin_token_from_the_environment_when_the_rc_has_no_key(monkeypatch):
    monkeypatch.setenv("OPERATIONS_ADMIN_TOKEN", "ops_temp")
    api = api_for({"OPERATIONS_API_URL": "http://localhost:7010"}, quiet=True)
    assert api.headers["X-API-Key"] == "ops_temp"


def test_the_rc_key_wins_over_the_environment(monkeypatch):
    monkeypatch.setenv("OPERATIONS_ADMIN_TOKEN", "ops_temp")
    api = api_for({"OPERATIONS_API_URL": "http://localhost:7010", "OPERATIONS_API_KEY": "ops_rc"},
                  quiet=True)
    assert api.headers["X-API-Key"] == "ops_rc"


def test_no_key_anywhere_is_still_a_clear_error(monkeypatch):
    monkeypatch.delenv("OPERATIONS_ADMIN_TOKEN", raising=False)
    with pytest.raises(click.ClickException, match="No operations.do credential"):
        api_for({"OPERATIONS_API_URL": "http://localhost:7010"}, quiet=True)


def test_client_and_queue_headers_fall_back_to_the_admin_token(monkeypatch):
    from operations.commands import client_sync, queue
    monkeypatch.setenv("OPERATIONS_ADMIN_TOKEN", "ops_admin_tmp")
    for mod in (client_sync, queue):
        assert mod._headers({}, None)["X-API-Key"] == "ops_admin_tmp"
        assert mod._headers({"OPERATIONS_API_KEY": "ops_rc"}, None)["X-API-Key"] == "ops_rc"
