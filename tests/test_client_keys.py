"""`operationsdo client key grant|revoke-scope` and `dns grant` — which route, which credential.

An API key never changes scopes (it must not widen itself): with the owner's session the change
goes to `PATCH /sdk/api-keys/<key>`; without one, to the LOCAL operations.do's
`/internal/keys/scopes`, naming the owner.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from sdk_http import route_sdk_http
from operations.cli import cli

RC = """[DEFAULT]
OPERATIONS_API_URL=https://api.operations.do
OPERATIONS_API_KEY=ops_1a2b3c4dFAKEFAKEFAKEFAKEFAKEFAKE
OPERATIONS_CLIENT_ID=musicapp

[production]
"""

GRANT = "client:musicapp:dns:storybook.music.example:write"
KEY = {"id": "k1", "name": "ci:musicapp", "key_prefix": "ops_1a2b3c4d", "is_active": True,
       "scopes": ["client:musicapp:read", "client:musicapp:write", GRANT],
       "added": [GRANT], "removed": []}


class Reply:
    def __init__(self, data, status=200, message=""):
        self.status_code = status
        self.content = json.dumps({"error": status >= 400, "ui_message": message, "data": data}).encode()
        self.text = self.content.decode()

    def json(self):
        return json.loads(self.content)


@pytest.fixture
def recorder(monkeypatch):
    calls, replies = [], []

    def fake(method, url, headers=None, params=None, json=None, timeout=None):
        calls.append({"method": method, "url": url, "headers": headers, "json": json})
        return replies.pop(0) if replies else Reply(KEY)

    route_sdk_http(monkeypatch, fake)
    for var in ("OPERATIONS_SESSION_TOKEN", "OPERATIONS_OWNER_EMAIL", "INTERNAL_API_SECRET"):
        monkeypatch.delenv(var, raising=False)
    return calls, replies


@pytest.fixture
def rc(tmp_path):
    path = tmp_path / "musicapp.operationsdorc"
    path.write_text(RC)
    return str(path)


def run(rc, *args):
    return CliRunner().invoke(cli, ["-c", rc, "-t", "production", *args])


def test_grant_without_a_session_goes_to_the_local_internal_route(rc, recorder):
    calls, _ = recorder
    result = run(rc, "client", "key", "grant", "ci:musicapp", GRANT, "--owner", "owner@example.com")
    assert result.exit_code == 0, result.output
    call = calls[0]
    assert (call["method"], call["url"]) == ("POST", "http://localhost:7010/api/v1/internal/keys/scopes")
    assert call["json"] == {"owner_email": "owner@example.com", "key": "ci:musicapp",
                            "add_scopes": [GRANT], "remove_scopes": []}
    assert "X-API-Key" not in call["headers"]          # the rc's key is never the credential
    assert f"added {GRANT}" in result.output


def test_grant_with_the_owners_session_patches_the_rcs_operations_do(rc, recorder):
    calls, _ = recorder
    result = run(rc, "client", "key", "grant", "ci:musicapp", GRANT, "--session", "session-jwt")
    assert result.exit_code == 0, result.output
    call = calls[0]
    assert (call["method"], call["url"]) == ("PATCH", "https://api.operations.do/api/v1/sdk/api-keys/ci%3Amusicapp")
    assert call["headers"]["SAAS-TOKEN"] == "session-jwt"
    assert call["json"] == {"add_scopes": [GRANT], "remove_scopes": []}


def test_revoke_scope_sends_remove(rc, recorder):
    calls, replies = recorder
    replies.append(Reply({**KEY, "added": [], "removed": [GRANT]}))
    result = run(rc, "client", "key", "revoke-scope", "ops_1a2b3c4d", GRANT, "--owner", "o@example.com")
    assert result.exit_code == 0, result.output
    assert calls[0]["json"]["remove_scopes"] == [GRANT] and calls[0]["json"]["add_scopes"] == []


def test_without_session_or_owner_it_explains_both_ways(rc, recorder):
    calls, _ = recorder
    result = run(rc, "client", "key", "grant", "ci:musicapp", GRANT)
    assert result.exit_code == 1
    assert "--owner" in result.output and "--session" in result.output and calls == []


def test_a_refused_scope_shows_the_servers_message(rc, recorder):
    _, replies = recorder
    msg = "Malformed DNS grant 'client:musicapp:dns:X:write'. Use client:<slug>:dns:<zone-or-name>:read"
    replies.append(Reply(None, 400, msg))
    result = run(rc, "client", "key", "grant", "ci:musicapp", "client:musicapp:dns:X:write",
                 "--owner", "o@example.com")
    assert result.exit_code == 1 and msg in result.output


def test_dns_grant_adds_the_scope_to_the_rcs_own_key_by_prefix(rc, recorder):
    calls, _ = recorder
    result = run(rc, "dns", "grant", "Storybook.music.example.", "--write", "--owner", "o@example.com")
    assert result.exit_code == 0, result.output
    assert calls[0]["json"]["key"] == "ops_1a2b3c4d"           # the prefix, never the key itself
    assert calls[0]["json"]["add_scopes"] == [GRANT]
    assert "FAKEFAKE" not in json.dumps(calls[0]["json"])


def test_dns_grant_defaults_to_read(rc, recorder):
    calls, _ = recorder
    assert run(rc, "dns", "grant", "music.example", "--owner", "o@example.com").exit_code == 0
    assert calls[0]["json"]["add_scopes"] == ["client:musicapp:dns:music.example:read"]
