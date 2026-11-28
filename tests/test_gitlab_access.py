"""gitlab_access — an rc without GITLAB_TOKEN reaches GitLab through operations.do.

Pins: which route is chosen, how a GitLab URL is re-pointed, that `_api_request`
sends the operations.do key and not a GitLab token, and that machine credentials
are minted once per purpose and run.
"""

from __future__ import annotations

import json

import click
import pytest

from operations import gitlab_access
from operations.commands import ci_vars

RC_OPS = {"OPERATIONS_API_URL": "http://localhost:7010", "OPERATIONS_API_KEY": "ops_k",
          "OPERATIONS_CLIENT_ID": "adsapp"}


@pytest.fixture(autouse=True)
def _fresh_cache():
    gitlab_access._minted.clear()
    yield
    gitlab_access._minted.clear()


def test_a_legacy_token_still_wins():
    access = gitlab_access.resolve({**RC_OPS, "GITLAB_TOKEN": "glpat-x"})
    assert not access.via_ops
    assert access.headers == {"PRIVATE-TOKEN": "glpat-x"}
    assert access.url("https://gitlab.com/api/v4/projects/1") == "https://gitlab.com/api/v4/projects/1"


def test_without_a_token_it_goes_through_operations_do():
    access = gitlab_access.resolve(RC_OPS)
    assert access.via_ops and access.headers == {"X-API-Key": "ops_k"}
    assert access.url("https://gitlab.com/api/v4/projects/a%2Fb/variables") == (
        "http://localhost:7010/api/v1/gitlab/clients/adsapp/api/v4/projects/a%2Fb/variables")
    assert access.project("pamfilico%2Foperationsdo") == "_"


def test_no_route_at_all_is_a_clear_error():
    with pytest.raises(click.ClickException, match="OPERATIONS_CLIENT_ID"):
        gitlab_access.resolve({"OPERATIONS_API_KEY": "ops_k"})
    assert gitlab_access.resolve({}, required=False) is None


def test_api_request_sends_the_ops_key_to_the_proxy(monkeypatch):
    seen = {}

    class Resp:
        status = 200

        def read(self):
            return b'{"ok": true}'

        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def fake_urlopen(req):
        seen["url"] = req.full_url
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        return Resp()

    monkeypatch.setattr(ci_vars.urllib.request, "urlopen", fake_urlopen)
    status, body = ci_vars._api_request(
        "GET", f"{ci_vars.GITLAB_API}/projects/_/variables", gitlab_access.resolve(RC_OPS))
    assert status == 200 and body == {"ok": True}
    assert seen["url"].startswith("http://localhost:7010/api/v1/gitlab/clients/adsapp/api/v4/")
    assert seen["headers"]["x-api-key"] == "ops_k"
    assert "private-token" not in seen["headers"]


def test_machine_credential_is_minted_once_per_purpose(monkeypatch):
    calls = []

    class Resp:
        status_code = 201

        def json(self):
            return {"error": False, "data": {"username": "gitlab+deploy-token-9",
                                             "token": "gldt-abc"}}

    def fake_post(url, headers=None, json=None, timeout=None):
        calls.append((url, json))
        return Resp()

    monkeypatch.setattr(gitlab_access.requests, "post", fake_post)
    a = gitlab_access.machine_credential(RC_OPS, "droplet")
    b = gitlab_access.machine_credential(RC_OPS, "droplet")
    assert a is b and len(calls) == 1
    url, body = calls[0]
    assert url == "http://localhost:7010/api/v1/gitlab/clients/adsapp/deploy-tokens"
    assert body == {"purpose": "droplet", "scopes": ["read_repository", "read_registry"],
                    "expires_in_days": 90}
    assert (a.username, a.password) == ("gitlab+deploy-token-9", "gldt-abc")


def test_machine_credential_with_a_legacy_token_mints_nothing(monkeypatch):
    monkeypatch.setattr(gitlab_access.requests, "post",
                        lambda *a, **k: pytest.fail("must not call operations.do"))
    cred = gitlab_access.machine_credential({"GITLAB_TOKEN": "glpat-x"}, "droplet")
    assert cred.username is None and cred.password == "glpat-x"


def test_git_url_carries_the_deploy_token_user():
    cred = gitlab_access.Credential("gitlab+deploy-token-9", "gldt-abc", via_ops=True)
    assert gitlab_access.git_url("https://gitlab.com/a/b.git", cred) == (
        "https://gitlab%2Bdeploy-token-9:gldt-abc@gitlab.com/a/b.git")
    legacy = gitlab_access.Credential(None, "glpat-x", via_ops=False)
    assert gitlab_access.git_url("https://gitlab.com/a/b.git", legacy) == (
        "https://oauth2:glpat-x@gitlab.com/a/b.git")
    assert gitlab_access.git_url("https://gitlab.com/a/b.git", None) == "https://gitlab.com/a/b.git"


def test_logged_ssh_commands_never_carry_a_url_credential():
    from operations.ssh import redact
    cmd = "git clone -b main https://oauth2:glpat-secret@gitlab.com/a/b.git /opt/x"
    assert redact(cmd) == "git clone -b main https://oauth2:***@gitlab.com/a/b.git /opt/x"
    assert redact("git remote set-url origin 'https://gitlab%2Bdeploy-token-1:gldt-x@gitlab.com/a.git'") == (
        "git remote set-url origin 'https://gitlab%2Bdeploy-token-1:***@gitlab.com/a.git'")
    assert redact("docker compose up -d") == "docker compose up -d"


def test_gitlab_specific_identity_overrides_the_general_one():
    rc = {**RC_OPS, "OPERATIONS_GITLAB_CLIENT": "examplesuite",
          "OPERATIONS_GITLAB_API_KEY": "ops_suite", "OPERATIONS_GITLAB_API_URL": "http://local:7010"}
    access = gitlab_access.resolve(rc)
    assert access.base == "http://local:7010/api/v1/gitlab/clients/examplesuite/api/v4"
    assert access.headers == {"X-API-Key": "ops_suite"}
