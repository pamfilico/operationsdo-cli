"""`operationsdo smtp2go` against a fake operations.do: the key never reaches argv or output."""

import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import smtp2go

SECRET = "api-" + "D" * 32

DETAIL = {
    "id": "k1", "label": "agency.example", "key_hint": "api-…DDDD", "is_active": True, "last_error": None,
    "capabilities": {"domain/view": True, "api_keys/view": False}, "subaccounts": 1,
    "domains": ["agency.example", "two.example"], "smtp_users": 2, "api_keys": 1,
    "cycle": {"used": 17, "max": 10000},
    "accounts": [
        {"id": "a1", "kind": "account", "external_id": "self", "name": "agency.example", "email": None, "status": None,
         "cycle": {"used": 17, "max": 10000},
         "domains": [{"fulldomain": "agency.example", "dkim": {"verified": True}, "return_path": {"verified": True},
                      "tracking": {"verified": True, "domain": "link.agency.example"}}],
         "smtp_users": [{"username": "operationsdo", "status": "allowed", "sending_allowed": True}],
         "api_keys": [{"key_id": "api-11A12763BF18", "status": "allowed", "endpoints": 66}]},
        {"id": "a2", "kind": "subaccount", "external_id": "sub9", "name": "two", "email": None, "status": "Active",
         "cycle": {"used": 0, "max": 2000},
         "domains": [{"fulldomain": "two.example", "dkim": {"verified": False}, "return_path": {"verified": True},
                      "tracking": {"verified": None, "domain": None}}],
         "smtp_users": [{"username": "two-prod", "status": "allowed", "sending_allowed": True}],
         "api_keys": [], "held_keys": [{"label": "two own key", "key_hint": "api-…FFFF"}]},
    ],
}


class FakeApi:
    def __init__(self):
        self.calls = []

    def get(self, path, **kw):
        self.calls.append(("GET", path, None))
        if path == "/smtp2go/keys":
            return [{k: v for k, v in DETAIL.items() if k != "accounts"},
                    {"id": "k2", "label": "two own key", "key_hint": "api-…FFFF", "is_active": True, "last_error": None,
                     "subaccounts": 0, "domains": ["two.example"], "smtp_users": 1, "api_keys": 0, "cycle": None,
                     "nested_under": {"master_key_id": "k1", "account_name": "two", "subaccount_id": "sub9"}}]
        if path == "/smtp2go/domains":
            return [{**DETAIL["accounts"][0]["domains"][0], "account": {"kind": "account", "name": "agency.example"},
                     "key": {"label": "agency.example"}}]
        return DETAIL

    def post(self, path, body=None, **kw):
        self.calls.append(("POST", path, body))
        if path == "/smtp2go/sync":
            return [{"label": "agency.example", "ok": True, "subaccounts": 4, "domains": 6, "smtp_users": 16}]
        return DETAIL

    def call(self, method, path, body=None, **kw):
        self.calls.append((method, path, body))
        return {**DETAIL, **(body or {}), "key_hint": "api-…EEEE"} if body and "api_key" in body else {**DETAIL, **(body or {})}

    def delete(self, path, **kw):
        self.calls.append(("DELETE", path, None))
        return {"deleted": "k1"}


@pytest.fixture
def fake(monkeypatch, tmp_path):
    api = FakeApi()
    monkeypatch.setattr(smtp2go, "api_for", lambda config, token, api_url: api)
    monkeypatch.setenv("OPERATIONS_SMTP2GO_API_KEY", "ops_test")
    monkeypatch.setenv("OPERATIONSDO_NO_UPDATE_CHECK", "1")
    monkeypatch.chdir(tmp_path)
    return api


def run(*args, input=None):
    return CliRunner().invoke(cli, ["smtp2go", *args], input=input)


def test_add_reads_the_key_from_stdin_and_never_prints_it(fake):
    result = run("add", "agency.example", "--key-stdin", input=SECRET + "\n")
    assert result.exit_code == 0, result.output
    assert fake.calls[-1] == ("POST", "/smtp2go/keys", {"label": "agency.example", "api_key": SECRET})
    assert SECRET not in result.output
    assert "two" in result.output and "sub-account sub9" in result.output


def test_list_and_show_by_label(fake):
    assert "agency.example, two.example" in run("list").output
    result = run("show", "AGENCY.EXAMPLE")
    assert result.exit_code == 0, result.output
    assert ("GET", "/smtp2go/keys/k1", None) in fake.calls
    assert "two-prod" in result.output and "api-11A12763BF18" in result.output


def test_unknown_key_names_the_known_ones(fake):
    result = run("show", "nope")
    assert result.exit_code == 1 and "Known: agency.example" in result.output


def test_rotate_patches_the_same_row(fake):
    result = run("rotate", "agency.example", "--key-stdin", input=SECRET + "\n")
    assert result.exit_code == 0, result.output
    assert fake.calls[-1] == ("PATCH", "/smtp2go/keys/k1", {"api_key": SECRET})
    assert "api-…DDDD → api-…EEEE" in result.output and SECRET not in result.output


def test_sync_all_and_domains(fake):
    assert "4 sub-accounts · 6 domains · 16 SMTP users" in run("sync").output
    assert "agency.example" in run("domains").output


def test_remove_asks_unless_yes(fake):
    assert run("remove", "agency.example", input="n\n").exit_code == 1
    assert not any(c[0] == "DELETE" for c in fake.calls)
    assert run("remove", "agency.example", "--yes").exit_code == 0
    assert fake.calls[-1] == ("DELETE", "/smtp2go/keys/k1", None)


def test_no_credential_says_how_to_get_one(monkeypatch, tmp_path):
    monkeypatch.delenv("OPERATIONS_SMTP2GO_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    result = run("list")
    assert result.exit_code == 1 and "smtp2go:read" in result.output


def test_a_subaccounts_own_key_is_listed_under_its_master(fake):
    output = run("list").output
    lines = output.splitlines()
    master = next(i for i, line in enumerate(lines) if line.startswith("agency.example"))
    assert "↳ two own key api-…FFFF  — own key of sub-account two" in lines[master + 2]
    assert not any(line.startswith("two own key") for line in lines)
    assert "own key  two own key" in run("show", "agency.example").output
