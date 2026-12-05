"""`operationsdo do dns` — which operations.do route each command uses, and no DigitalOcean token.

An rc that names its client (`OPERATIONS_CLIENT_ID`) uses the per-client routes, authorised by the
key's DNS grants; an rc without one uses the account-wide routes. Nothing falls back to
DigitalOcean: a missing grant shows operations.do's own message.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from sdk_http import route_sdk_http
from operations.cli import cli

API = "http://localhost:7010/api/v1"
CLIENT_RECORDS = f"{API}/sdk/dns/clients/musicapp/records"

CLIENT_RC = """[DEFAULT]
OPERATIONS_API_URL=http://localhost:7010
OPERATIONS_API_KEY=ops_musicapp_key
OPERATIONS_CLIENT_ID=musicapp
OPERATIONS_GITLAB_CLIENT=mediaapps

[production]
"""

ACCOUNT_RC = """[DEFAULT]
OPERATIONS_API_URL=http://localhost:7010
OPERATIONS_API_KEY=ops_account_dns_key

[production]
"""


class Reply:
    def __init__(self, data, status=200, message=""):
        self.status_code = status
        body = {"error": status >= 400, "ui_message": message, "data": data}
        self.content = json.dumps(body).encode()
        self.text = self.content.decode()

    def json(self):
        return json.loads(self.content)


@pytest.fixture
def recorder(monkeypatch):
    calls, replies = [], []

    def fake(method, url, headers=None, params=None, json=None, timeout=None):
        calls.append({"method": method, "url": url, "headers": headers, "params": params, "json": json})
        return replies.pop(0) if replies else Reply({})

    route_sdk_http(monkeypatch, fake)

    def no_digitalocean(*_a, **_k):
        raise AssertionError("DNS must never reach DigitalOcean directly")

    monkeypatch.setattr("operations.do_client.resolve_token", no_digitalocean)
    return calls, replies


def _rc(tmp_path, text):
    path = tmp_path / "app.operationsdorc"
    path.write_text(text)
    return str(path)


def run(rc, *args):
    return CliRunner().invoke(cli, ["-c", rc, "-t", "production", "dns", *args])


def test_client_rc_lists_records_through_its_own_client_route(tmp_path, recorder):
    calls, replies = recorder
    replies.append(Reply({"records": [{"id": 7, "type": "CNAME", "name": "storybook",
                                       "data": "pamfilico.gitlab.io.", "ttl": 1800}]}))
    result = run(_rc(tmp_path, CLIENT_RC), "list-records", "--domain", "music.example")
    assert result.exit_code == 0, result.output
    # its OWN client, not the suite named by OPERATIONS_GITLAB_CLIENT
    assert calls[0]["url"] == CLIENT_RECORDS and calls[0]["params"] == {"domain": "music.example"}
    assert calls[0]["headers"]["X-API-Key"] == "ops_musicapp_key"
    assert "storybook" in result.output and "pamfilico.gitlab.io." in result.output


def test_client_rc_creates_a_record_through_its_grant(tmp_path, recorder):
    calls, replies = recorder
    replies += [Reply({"records": []}),
                Reply({"id": 9, "type": "CNAME", "name": "storybook", "data": "pamfilico.gitlab.io."}, 201)]
    result = run(_rc(tmp_path, CLIENT_RC), "create-record", "--domain", "music.example", "--type", "CNAME",
                 "--name", "storybook", "--data", "pamfilico.gitlab.io.", "--ttl", "1800")
    assert result.exit_code == 0, result.output
    post = calls[-1]
    assert (post["method"], post["url"]) == ("POST", CLIENT_RECORDS)
    assert post["json"] == {"type": "CNAME", "name": "storybook", "data": "pamfilico.gitlab.io.",
                            "ttl": 1800, "domain": "music.example"}


def test_client_rc_deletes_by_id_on_the_client_route(tmp_path, recorder):
    calls, replies = recorder
    replies.append(Reply({"deleted": 9}))
    result = run(_rc(tmp_path, CLIENT_RC), "delete-record", "--domain", "music.example", "--record-id", "9")
    assert result.exit_code == 0, result.output
    assert (calls[0]["method"], calls[0]["url"]) == ("DELETE", f"{CLIENT_RECORDS}/9")
    assert calls[0]["params"] == {"domain": "music.example"}


def test_a_missing_grant_shows_the_servers_message_and_never_falls_back(tmp_path, recorder):
    calls, replies = recorder
    msg = ("This API key has no DNS grant for client 'musicapp'. It needs "
           "'client:musicapp:dns:<zone-or-name>:write'")
    replies += [Reply({"records": []}), Reply(None, 403, msg)]
    result = run(_rc(tmp_path, CLIENT_RC), "create-record", "--domain", "music.example", "--type", "TXT",
                 "--name", "x", "--data", "y")
    assert result.exit_code == 1
    assert msg in result.output
    assert "doctl" not in result.output and "DigitalOcean API directly" not in result.output
    assert all("/sdk/dns/clients/musicapp/" in c["url"] for c in calls)


def test_client_rc_cannot_create_a_zone(tmp_path, recorder):
    calls, _ = recorder
    result = run(_rc(tmp_path, CLIENT_RC), "add-domain", "--domain", "new.example")
    assert result.exit_code == 1
    assert "account-wide" in result.output and calls == []


def test_account_rc_uses_the_account_routes(tmp_path, recorder):
    calls, replies = recorder
    replies += [Reply([{"id": 1, "type": "A", "name": "@", "data": "203.0.113.7", "ttl": 300}]),
                Reply({"deleted": 1})]
    rc = _rc(tmp_path, ACCOUNT_RC)
    assert run(rc, "list-records", "--domain", "example.com").exit_code == 0
    assert run(rc, "delete-record", "--domain", "example.com", "--record-id", "1").exit_code == 0
    assert calls[0]["url"] == f"{API}/sdk/dns/records" and calls[0]["params"] == {"domain": "example.com"}
    assert (calls[1]["method"], calls[1]["url"]) == ("DELETE", f"{API}/sdk/dns/records")
    assert calls[1]["json"] == {"domain": "example.com", "record_id": 1}


def test_no_operations_key_is_an_error_not_a_digitalocean_call(tmp_path, recorder):
    rc = _rc(tmp_path, "[DEFAULT]\nOPERATIONS_API_URL=http://localhost:7010\n\n[production]\n")
    result = run(rc, "list-records", "--domain", "example.com")
    assert result.exit_code == 1
    assert "No OPERATIONS_API_KEY" in result.output


def test_dns_with_no_rc_uses_the_admin_token(monkeypatch):
    from operations.commands import dns as dns_cmd
    monkeypatch.setenv("OPERATIONS_ADMIN_TOKEN", "ops_admin_tmp")
    client = dns_cmd._DnsClient(None)
    assert client.mode == "account"
    monkeypatch.delenv("OPERATIONS_ADMIN_TOKEN")
    import click, pytest
    with pytest.raises(click.ClickException, match="OPERATIONS_API_KEY"):
        dns_cmd._DnsClient(None)
