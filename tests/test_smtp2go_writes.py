"""`operationsdo smtp2go subaccount|domain|user` against a fake operations.do.

Pins what each write sends, that DNS goes through the per-client grant, that a new SMTP user's
password only ever reaches the local rc by pulling the stored rc (never argv, never output), and
that a local rc which differs from the stored one stops everything before SMTP2GO is touched.
"""

import stat

import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import smtp2go

NEW_PASSWORD = "N" * 43
RC = "[production]\nSMTP_USER=old\nSMTP_PASSWORD=old-secret\nEMAIL_SERVER_PASSWORD=old-secret\n"
RECORDS = [
    {"purpose": "dkim", "type": "CNAME", "name": "s7._domainkey", "fqdn": "s7._domainkey.example.com",
     "value": "dkim.smtp2go.net", "verified": False},
    {"purpose": "return_path", "type": "CNAME", "name": "em7", "fqdn": "em7.example.com",
     "value": "return.smtp2go.net", "verified": False},
    {"purpose": "tracking", "type": "CNAME", "name": "link", "fqdn": "link.example.com",
     "value": "track.smtp2go.net", "verified": False},
]


class FakeApi:
    def __init__(self):
        self.calls = []
        self.stored_rc = RC
        self.verify_answers = [False, True]

    def get(self, path, **kw):
        self.calls.append(("GET", path, None))
        if path == "/smtp2go/keys":
            return [{"id": "k1", "label": "agency.example", "key_hint": "api-…DDDD"}]
        if path == "/user/clients":
            return [{"id": "c1", "slug": "myapp"}]
        raise AssertionError(path)

    def post(self, path, body=None, **kw):
        self.calls.append(("POST", path, body))
        if path == "/user/clients/c1/rc":
            return {"rc_text": self.stored_rc}
        if path == "/smtp2go/keys/k1/subaccounts":
            return {"subaccount_id": "abc123", "name": body["fullname"], "limit": body["limit"], "state": "Active"}
        if path == "/smtp2go/keys/k1/domains":
            return {"domain": body["domain"], "subaccount_id": body["subaccount_id"], "records": RECORDS,
                    "verified": False, "dkim_verified": False, "return_path_verified": False}
        if path == "/smtp2go/keys/k1/domains/verify":
            ok = self.verify_answers.pop(0)
            return {"domain": body["domain"], "records": [{**r, "verified": ok} for r in RECORDS],
                    "verified": ok, "dkim_verified": ok, "return_path_verified": ok}
        if path == "/smtp2go/keys/k1/smtp-users":
            # operations.do writes the generated password into the stored rc; the answer has none.
            self.stored_rc = RC.replace("old-secret", NEW_PASSWORD).replace("SMTP_USER=old", f"SMTP_USER={body['username']}")
            return {"username": body["username"], "subaccount_id": body["subaccount_id"], "client": "myapp",
                    "target": body["target"], "password_keys": body["password_keys"], "user_keys": body["user_keys"],
                    "fingerprint": "0123456789", "length": 43,
                    "rate_limit": ({"value": body["rate_limit"], "period": body["rate_period"]}
                                   if body.get("rate_limit") else None)}
        raise AssertionError(path)


class FakeDns:
    def __init__(self):
        self.mode = "client"
        self.upserts = []
        self.dns = self

    def upsert(self, kind, name, value, ttl=300, domain=None):
        self.upserts.append((kind, name, value, ttl, domain))
        return {"fqdn": name, "data": value}


@pytest.fixture
def fake(monkeypatch, tmp_path):
    api = FakeApi()
    dns = FakeDns()
    monkeypatch.setattr(smtp2go, "api_for", lambda config, token, api_url: api)
    monkeypatch.setattr(smtp2go, "_DnsClient", lambda config: dns)
    monkeypatch.setattr(smtp2go.time, "sleep", lambda s: None)
    monkeypatch.setenv("OPERATIONS_SMTP2GO_API_KEY", "ops_test")
    monkeypatch.setenv("OPERATIONSDO_NO_UPDATE_CHECK", "1")
    monkeypatch.chdir(tmp_path)
    api.dns = dns
    return api


def run(*args):
    return CliRunner().invoke(cli, ["smtp2go", *args])


def test_subaccount_create_sends_the_name_and_limit(fake):
    result = run("subaccount", "create", "agency.example", "myapp", "--limit", "2000")
    assert result.exit_code == 0, result.output
    assert ("POST", "/smtp2go/keys/k1/subaccounts", {"fullname": "myapp", "limit": 2000}) in fake.calls
    assert "id abc123" in result.output and "--subaccount abc123 --dns" in result.output


def test_domain_add_with_dns_creates_each_cname_through_the_client_grant(fake):
    result = run("domain", "add", "agency.example", "example.com", "--subaccount", "abc123", "--dns")
    assert result.exit_code == 0, result.output
    assert ("POST", "/smtp2go/keys/k1/domains", {"domain": "example.com", "subaccount_id": "abc123"}) in fake.calls
    assert fake.dns.upserts == [
        ("CNAME", "s7._domainkey.example.com", "dkim.smtp2go.net.", 3600, "example.com"),
        ("CNAME", "em7.example.com", "return.smtp2go.net.", 3600, "example.com"),
        ("CNAME", "link.example.com", "track.smtp2go.net.", 3600, "example.com"),
    ]


def test_domain_add_without_dns_only_prints_the_records(fake):
    result = run("domain", "add", "agency.example", "example.com")
    assert result.exit_code == 0, result.output
    assert fake.dns.upserts == []
    assert "s7._domainkey.example.com" in result.output and "dkim.smtp2go.net" in result.output


def test_domain_verify_waits_until_smtp2go_says_verified(fake):
    result = run("domain", "verify", "agency.example", "example.com", "--subaccount", "abc123", "--wait", "120")
    assert result.exit_code == 0, result.output
    assert [c for c in fake.calls if c[1].endswith("/verify")] == [
        ("POST", "/smtp2go/keys/k1/domains/verify", {"domain": "example.com", "subaccount_id": "abc123"})] * 2
    assert "not yet" in result.output and "verified (DKIM + return-path)" in result.output


def test_domain_verify_without_wait_fails_when_not_verified(fake):
    result = run("domain", "verify", "agency.example", "example.com")
    assert result.exit_code == 1 and "not verified yet" in result.output


def test_user_create_pulls_the_new_rc_and_never_prints_the_password(fake, tmp_path):
    rc = tmp_path / ".operationsdorc"
    rc.write_text(RC)
    result = run("user", "create", "agency.example", "myapp-prod", "--subaccount", "abc123", "--client", "myapp",
                 "--password-keys", "SMTP_PASSWORD,EMAIL_SERVER_PASSWORD", "--user-keys", "SMTP_USER")
    assert result.exit_code == 0, result.output
    assert ("POST", "/smtp2go/keys/k1/smtp-users", {
        "username": "myapp-prod", "subaccount_id": "abc123", "client": "myapp",
        "password_keys": ["SMTP_PASSWORD", "EMAIL_SERVER_PASSWORD"], "user_keys": ["SMTP_USER"],
        "target": "production", "description": None}) in fake.calls
    assert f"SMTP_PASSWORD={NEW_PASSWORD}" in rc.read_text() and "SMTP_USER=myapp-prod" in rc.read_text()
    assert stat.S_IMODE(rc.stat().st_mode) == 0o600
    assert NEW_PASSWORD not in result.output and "old-secret" not in result.output
    assert "43 chars, fp 0123456789" in result.output


def test_user_create_refuses_when_the_local_rc_differs_from_the_stored_one(fake, tmp_path):
    rc = tmp_path / ".operationsdorc"
    rc.write_text(RC.replace("old-secret", "local-edit"))
    result = run("user", "create", "agency.example", "myapp-prod", "--client", "myapp",
                 "--password-keys", "SMTP_PASSWORD")
    assert result.exit_code == 1 and "differs from the rc stored for myapp" in result.output
    assert not any(c[1] == "/smtp2go/keys/k1/smtp-users" for c in fake.calls)
    assert "local-edit" not in result.output and "old-secret" not in result.output
    assert "SMTP_PASSWORD=<redacted>" in result.output


def test_user_create_with_a_daily_cap(fake, tmp_path):
    (tmp_path / ".operationsdorc").write_text(RC)
    result = run("user", "create", "agency.example", "myapp-prod", "--client", "myapp",
                 "--password-keys", "SMTP_PASSWORD", "--rate-limit", "10")
    assert result.exit_code == 0, result.output
    sent = next(c[2] for c in fake.calls if c[1] == "/smtp2go/keys/k1/smtp-users")
    assert (sent["rate_limit"], sent["rate_period"]) == (10, "1 day")
    assert "capped at 10 emails per 1 day" in result.output
