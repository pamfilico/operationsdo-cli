"""`operationsdo smtp2go user set | limit-all | limit-restore` against a fake operations.do."""

import json

import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import smtp2go

KEYS = [{"id": "k1", "label": "agency", "is_active": True},
        {"id": "k2", "label": "shop", "is_active": True},
        {"id": "k3", "label": "sub own key", "is_active": True, "nested_under": {"master_key_id": "k1"}}]
DETAIL = {
    "k1": {"accounts": [
        {"kind": "account", "external_id": "self", "name": "agency.example",
         "smtp_users": [{"username": "web", "status": "allowed", "rate_limit": None},
                        {"username": "already", "status": "allowed", "rate_limit": {"value": 10, "period": "1 day"}}]},
        {"kind": "subaccount", "external_id": "sub9", "name": "two",
         "smtp_users": [{"username": "two-prod", "status": "blocked", "rate_limit": {"value": 500, "period": "1 day"}}]}]},
    "k2": {"accounts": [{"kind": "account", "external_id": "self", "name": "shop.example",
                         "smtp_users": [{"username": "shop-app", "status": "allowed", "rate_limit": None}]}]},
}


class FakeApi:
    def __init__(self):
        self.patches = []

    def get(self, path, **kw):
        if path == "/smtp2go/keys":
            return KEYS
        if path.startswith("/smtp2go/keys/k3"):
            raise AssertionError("a nested sub-account key must not be walked twice")
        return DETAIL[path.rsplit("/", 1)[1]]

    def call(self, method, path, body=None, **kw):
        assert method == "PATCH"
        self.patches.append((path, body))
        cap = ({"value": body["rate_limit"], "period": body.get("rate_period") or "1 day"}
               if body.get("rate_limit") else None)
        status = body.get("status", "allowed")
        return {"before": {"status": "allowed", "rate_limit": None},
                "after": {"status": status, "rate_limit": cap if "rate_limit" in body else None}}


@pytest.fixture
def fake(monkeypatch, tmp_path):
    api = FakeApi()
    monkeypatch.setattr(smtp2go, "api_for", lambda config, token, api_url: api)
    monkeypatch.setenv("OPERATIONS_SMTP2GO_API_KEY", "ops_test")
    monkeypatch.setenv("OPERATIONSDO_NO_UPDATE_CHECK", "1")
    monkeypatch.chdir(tmp_path)
    return api


def run(*args):
    return CliRunner().invoke(cli, ["smtp2go", "user", *args])


def test_set_blocks_and_caps_one_user(fake):
    result = run("set", "agency", "two-prod", "--subaccount", "sub9", "--block", "--rate-limit", "5")
    assert result.exit_code == 0, result.output
    assert fake.patches == [("/smtp2go/keys/k1/smtp-users/two-prod",
                             {"subaccount_id": "sub9", "status": "blocked", "rate_limit": 5})]


def test_set_unblock_and_remove_cap(fake):
    assert run("set", "agency", "web", "--unblock").exit_code == 0
    assert run("set", "agency", "web", "--no-rate-limit").exit_code == 0
    assert [b for _, b in fake.patches] == [{"status": "allowed"}, {"rate_limit": None}]


def test_set_with_nothing_to_change_is_refused(fake):
    result = run("set", "agency", "web")
    assert result.exit_code == 2 and fake.patches == []


def test_limit_all_snapshots_first_then_caps_each_user_once(fake, tmp_path):
    result = run("limit-all", "--snapshot", "snap.json", "--yes")
    assert result.exit_code == 0, result.output
    saved = json.loads((tmp_path / "snap.json").read_text())
    assert {u["username"] for u in saved} == {"web", "already", "two-prod", "shop-app"}
    assert next(u for u in saved if u["username"] == "two-prod")["rate_limit"] == {"value": 500, "period": "1 day"}
    assert sorted(p for p, _ in fake.patches) == [
        "/smtp2go/keys/k1/smtp-users/two-prod", "/smtp2go/keys/k1/smtp-users/web", "/smtp2go/keys/k2/smtp-users/shop-app"]
    assert dict(fake.patches)["/smtp2go/keys/k1/smtp-users/two-prod"] == {
        "rate_limit": 10, "rate_period": "1 day", "subaccount_id": "sub9"}


def test_limit_all_dry_run_changes_nothing(fake, tmp_path):
    result = run("limit-all", "--dry-run")
    assert result.exit_code == 0 and "3 of 4 user(s) would change" in result.output
    assert fake.patches == [] and not list(tmp_path.glob("smtp2go-limits-*.json"))


def test_limit_restore_puts_each_cap_back(fake, tmp_path):
    (tmp_path / "snap.json").write_text(json.dumps([
        {"key_id": "k1", "username": "web", "subaccount_id": None, "rate_limit": None},
        {"key_id": "k1", "username": "two-prod", "subaccount_id": "sub9", "rate_limit": {"value": 500, "period": "1 day"}}]))
    result = run("limit-restore", "snap.json", "--yes")
    assert result.exit_code == 0, result.output
    assert fake.patches == [("/smtp2go/keys/k1/smtp-users/web", {"rate_limit": None}),
                            ("/smtp2go/keys/k1/smtp-users/two-prod",
                             {"rate_limit": 500, "rate_period": "1 day", "subaccount_id": "sub9"})]
