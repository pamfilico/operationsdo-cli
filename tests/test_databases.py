"""Tests for `operationsdo do databases` — every command through operations.do (the SDK), none direct.

The SDK is faked (`_ops` is the one seam): no network, no DigitalOcean, no operations.do.
"""

import os
import stat
from types import SimpleNamespace

import pytest
from click.testing import CliRunner
from operationsdo_sdk import OperationsError

from operations.cli import cli
from operations.commands import databases as db_cmd

CLUSTER = {"id": "abc-123", "name": "pgcluster1", "engine": "pg", "region": {"slug": "fra1"},
           "status": "online", "num_nodes": 1}


class FakeDatabases:
    """Stands in for `operationsdo_sdk.do.Databases`; records every call."""

    def __init__(self, **answers):
        self.calls = []
        self.answers = answers
        self.clusters = answers.pop("clusters", [dict(CLUSTER)])

    def _record(self, _method, *args, **kwargs):
        self.calls.append((_method, args, kwargs))
        answer = self.answers.get(_method)
        if isinstance(answer, Exception):
            raise answer
        if callable(answer):
            return answer(*args, **kwargs)
        return answer if answer is not None else {}

    def list(self):
        self.calls.append(("list", (), {}))
        return self.clusters

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return lambda *a, **kw: self._record(name, *a, **kw)

    def called(self, name):
        return [(a, kw) for n, a, kw in self.calls if n == name]


class FakeMachines:
    def __init__(self, machines=None):
        self.machines = machines if machines is not None else [{"id": 594034940, "name": "web-1"}]

    def list(self, tag=None):
        return self.machines


def _patch(monkeypatch, dbs, machines=None):
    ops = SimpleNamespace(do=SimpleNamespace(databases=dbs), machines=machines or FakeMachines())
    monkeypatch.setattr(db_cmd, "_ops", lambda ctx: ops)
    return dbs


def run(args, input=None):
    return CliRunner().invoke(cli, ["do", "databases", *args], input=input)


# ── no key, no DigitalOcean ─────────────────────────────────────────────────────
def test_nothing_in_databases_reaches_digitalocean_directly():
    source = open(db_cmd.__file__).read()
    assert "client_from_ctx" not in source and "do_client" not in source
    assert "api.digitalocean.com" not in source and "import requests" not in source


def test_an_rc_without_operations_api_key_stops_with_a_clear_message(monkeypatch, tmp_path):
    monkeypatch.delenv("OPERATIONS_ADMIN_TOKEN", raising=False)
    monkeypatch.setenv("DIGITALOCEAN_ACCESS_TOKEN", "dop_v1_never_used")
    rc = tmp_path / "t.operationsdorc"
    rc.write_text("[DEFAULT]\nROOT_DOMAIN=example.com\n\n[production]\nDROPLET_IP=10.255.255.1\n")
    result = CliRunner().invoke(cli, ["-c", str(rc), "do", "databases", "list"])
    assert result.exit_code != 0
    assert "needs operations.do: add OPERATIONS_API_KEY to the rc" in result.output


def test_the_key_builds_an_sdk_client_for_the_rc_url(monkeypatch):
    monkeypatch.delenv("OPERATIONS_ADMIN_TOKEN", raising=False)
    ctx = SimpleNamespace(obj={"config": {"OPERATIONS_API_KEY": "ops_test",
                                          "OPERATIONS_API_URL": "http://localhost:7010/api/v1"}})
    client = db_cmd._ops(ctx)
    assert client._transport.base_url == "http://localhost:7010"
    assert client._transport.retries == 1
    assert hasattr(client.do, "databases")


def test_sdk_errors_become_click_errors_with_the_scope(monkeypatch):
    dbs = FakeDatabases(health=OperationsError("Insufficient scope", status_code=403))
    _patch(monkeypatch, dbs)
    result = run(["health", "pgcluster1"])
    assert result.exit_code == 1
    assert "operations.do (403): Insufficient scope" in result.output
    assert "databases:read" in result.output


# ── list and cluster resolution ─────────────────────────────────────────────────
def test_list_prints_the_clusters(monkeypatch):
    _patch(monkeypatch, FakeDatabases())
    result = run(["list"])
    assert result.exit_code == 0, result.output
    assert "pgcluster1" in result.output and "fra1" in result.output


def test_a_cluster_is_found_by_name_or_id(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(users={"users": []}))
    assert run(["users", "pgcluster1"]).exit_code == 0
    assert run(["users", "abc-123"]).exit_code == 0
    assert [a[0] for a, _ in dbs.called("users")] == ["abc-123", "abc-123"]


def test_an_unknown_cluster_is_refused(monkeypatch):
    _patch(monkeypatch, FakeDatabases())
    result = run(["users", "nope"])
    assert result.exit_code != 0 and "No managed database matching 'nope'" in result.output


# ── SDK-1: health, alerts, metrics, history ─────────────────────────────────────
HEALTH = {
    "cluster": {"id": "abc-123", "name": "pgcluster1", "engine": "pg", "version": "18",
                "region": "fra1", "status": "online", "size": "db-s-1vcpu-2gb", "num_nodes": 1,
                "monthly_usd": 15.15, "shared": False},
    "maintenance": {"day": "sunday", "hour": "03:00", "pending": False},
    "metrics": {
        "cpu": {"now": 93.0, "series": [[1000, 10.0], [4000, 50.0], [7600, 93.0]], "level": "err",
                "rule": {"value": 80, "window_minutes": 10}},
        "memory": {"now": 40.0, "series": [[7600, 40.0]], "level": "ok", "rule": None},
        "disk": {"now": 72.0, "series": [[7600, 72.0]], "level": "warn", "rule": None},
        "load_15": {"now": 0.5, "series": [[7600, 0.5]], "level": "ok", "rule": None},
    },
    "connections": {"now": 12, "limit": 22, "level": "ok"},
    "firing": 1,
    "watch": {"enabled": True, "last_checked_at": None, "every_minutes": 10},
}


def test_health_shows_the_numbers_and_exits_1_while_firing(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(health=HEALTH))
    result = run(["health", "pgcluster1"])
    assert result.exit_code == 1, result.output
    assert "93.0%" in result.output and "12 of 22" in result.output
    assert "1 problem(s) firing" in result.output
    assert dbs.called("health") == [(("abc-123", "24h"), {})]


def test_health_marks_the_shared_production_cluster(monkeypatch):
    shared = {**HEALTH, "firing": 0, "cluster": {**HEALTH["cluster"], "shared": True}}
    _patch(monkeypatch, FakeDatabases(health=shared))
    result = run(["health", "pgcluster1", "--range", "7d"])
    assert result.exit_code == 0 and "SHARED PRODUCTION" in result.output


def test_metrics_reads_the_health_route(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(health=HEALTH))
    result = run(["metrics", "pgcluster1", "--json"])
    assert result.exit_code == 0, result.output
    assert '"cpu_percent": 93.0' in result.output
    assert dbs.called("health") == [(("abc-123", "1h"), {})]


def test_history_picks_the_range_and_cuts_the_window(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(health=HEALTH))
    result = run(["history", "pgcluster1", "--since", "1h", "--metric", "cpu", "--json"])
    assert result.exit_code == 0, result.output
    assert dbs.called("health") == [(("abc-123", "1h"), {})]
    # 7600 - 3600 = 4000: the 1000 sample is outside the hour.
    assert "[\n          1000" not in result.output and "93.0" in result.output
    run(["history", "pgcluster1", "--since", "2d"])
    assert dbs.called("health")[-1] == (("abc-123", "7d"), {})


def test_history_refuses_a_series_operations_do_does_not_serve(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(health=HEALTH))
    result = run(["history", "pgcluster1", "--metric", "throughput"])
    assert result.exit_code != 0
    assert "not available through operations.do yet" in result.output
    assert dbs.calls == []


ALERTS = {
    "watch": {"enabled": True, "every_minutes": 10, "notify_email": False, "email_to": None,
              "last_checked_at": None},
    "rules": [{"id": "r-1111-aaaa", "metric": "cpu", "compare": "above", "value": 80,
               "window_minutes": 10, "enabled": True, "firing": True, "recommended": True}],
    "do_rules": [{"uuid": "d-2222-bbbb", "metric": "cpu", "compare": "above", "value": 80,
                  "window": "5m", "emails": ["ops@example.com"], "enabled": True,
                  "also_applies_to": []}],
    "do_rules_error": None,
    "problems": [{"id": "p1", "code": "cpu_high", "source": "operations.do",
                  "message": "CPU above 80 % for 10 min", "started_at": "2026-12-13T10:00:00Z",
                  "ended_at": None, "peak_value": 93.0}],
    "recommended_missing": False,
}


def test_alerts_with_a_cluster_shows_them(monkeypatch):
    _patch(monkeypatch, FakeDatabases(alerts=ALERTS))
    result = run(["alerts", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "r-1111-aaaa" in result.output and "d-2222-bbbb" in result.output
    assert "OPEN" in result.output and "CPU above 80 %" in result.output


def test_alerts_add_parses_above_and_for(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(create_rule={"id": "r9", "compare": "above", "value": 80}))
    result = run(["alerts", "add", "pgcluster1", "--metric", "cpu", "--above", "80", "--for", "10m"])
    assert result.exit_code == 0, result.output
    assert dbs.called("create_rule") == [(("abc-123",), {"metric": "cpu", "compare": "above",
                                                         "value": 80.0, "window_minutes": 10,
                                                         "enabled": None})]


@pytest.mark.parametrize("args", [["--above", "80", "--below", "10"], [], ["--above", "80", "--for", "15m"]])
def test_alerts_add_refuses_bad_input(monkeypatch, args):
    dbs = _patch(monkeypatch, FakeDatabases())
    result = run(["alerts", "add", "pgcluster1", "--metric", "cpu", *args])
    assert result.exit_code != 0
    assert dbs.called("create_rule") == []


def test_alerts_off_on_and_rm_our_rule_ask_nothing(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(alerts=ALERTS))
    assert run(["alerts", "off", "pgcluster1", "r-1111"]).exit_code == 0
    assert run(["alerts", "on", "pgcluster1", "r-1111-aaaa"]).exit_code == 0
    assert run(["alerts", "rm", "pgcluster1", "r-1111-aaaa"]).exit_code == 0
    assert dbs.called("update_rule") == [(("abc-123", "r-1111-aaaa"), {"enabled": False}),
                                         (("abc-123", "r-1111-aaaa"), {"enabled": True})]
    assert dbs.called("delete_rule") == [(("abc-123", "r-1111-aaaa"), {})]


def test_alerts_off_on_a_digitalocean_rule_asks_for_the_cluster_name(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(alerts=ALERTS))
    refused = run(["alerts", "off", "pgcluster1", "d-2222-bbbb"], input="wrong\n")
    assert refused.exit_code != 0 and dbs.called("update_do_rule") == []
    result = run(["alerts", "off", "pgcluster1", "d-2222-bbbb"], input="pgcluster1\n")
    assert result.exit_code == 0, result.output
    (args, kw), = dbs.called("update_do_rule")
    assert args == ("abc-123", "d-2222-bbbb")
    assert kw == {"confirm_name": "pgcluster1", "metric": "cpu", "compare": "above", "value": 80,
                  "window": "5m", "emails": ["ops@example.com"], "enabled": False}


def test_alerts_rm_a_digitalocean_rule_with_yes(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(alerts=ALERTS))
    assert run(["alerts", "rm", "pgcluster1", "d-2222-bbbb", "--yes"]).exit_code == 0
    assert dbs.called("delete_do_rule") == [(("abc-123", "d-2222-bbbb"), {"confirm_name": "pgcluster1"})]


def test_alerts_watch_sends_only_what_was_given(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(update_watch={"enabled": True, "every_minutes": 10}))
    result = run(["alerts", "watch", "pgcluster1", "--every", "10", "--email", "off"])
    assert result.exit_code == 0, result.output
    assert dbs.called("update_watch") == [(("abc-123",), {"every_minutes": 10, "notify_email": False})]


def test_alerts_recommended_and_check(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(
        restore_recommended_rules={"rules": [{"id": "r2", "metric": "disk", "compare": "above",
                                              "value": 80, "window_minutes": 10}]},
        check_now={"checked_at": "now", "opened": [], "closed": [], "firing": 0}))
    assert "+ disk above 80" in run(["alerts", "recommended", "pgcluster1"]).output
    assert run(["alerts", "check", "pgcluster1"]).exit_code == 0
    assert dbs.called("check_now") == [(("abc-123",), {})]


# ── SDK-2: plans and resize ─────────────────────────────────────────────────────
PLANS = {"current": {"size": "db-s-1vcpu-2gb", "num_nodes": 1, "monthly_usd": 15},
         "plans": [{"size": "db-s-1vcpu-1gb", "vcpu": 1, "memory_gb": 1, "monthly_usd": 15, "current": False},
                   {"size": "db-s-1vcpu-2gb", "vcpu": 1, "memory_gb": 2, "monthly_usd": 15, "current": True},
                   {"size": "db-s-2vcpu-4gb", "vcpu": 2, "memory_gb": 4, "monthly_usd": 30, "current": False}],
         "node_options": [1, 2, 3]}


def test_plans_marks_the_current_one(monkeypatch):
    _patch(monkeypatch, FakeDatabases(plans=PLANS))
    result = run(["plans", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "<-- current" in result.output and "db-s-2vcpu-4gb" in result.output and "+15" in result.output


def test_resize_asks_for_the_cluster_name(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(plans=PLANS))
    refused = run(["resize", "pgcluster1", "db-s-2vcpu-4gb"], input="pgcluster\n")
    assert refused.exit_code != 0 and "did not match" in refused.output
    assert dbs.called("resize") == []
    result = run(["resize", "pgcluster1", "db-s-2vcpu-4gb"], input="pgcluster1\n")
    assert result.exit_code == 0, result.output
    assert dbs.called("resize") == [(("abc-123",), {"size": "db-s-2vcpu-4gb", "num_nodes": 1,
                                                    "confirm_name": "pgcluster1"})]


def test_resize_yes_sends_the_name_itself(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(plans=PLANS))
    result = run(["resize", "abc-123", "db-s-2vcpu-4gb", "--nodes", "2", "--yes"])
    assert result.exit_code == 0, result.output
    assert dbs.called("resize")[0][1] == {"size": "db-s-2vcpu-4gb", "num_nodes": 2,
                                          "confirm_name": "pgcluster1"}


def test_resize_to_the_same_size_does_nothing(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(plans=PLANS))
    result = run(["resize", "pgcluster1", "db-s-1vcpu-2gb", "--yes"])
    assert "Nothing to do" in result.output and dbs.called("resize") == []


def test_resize_dry_run_changes_nothing(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(plans=PLANS))
    result = CliRunner().invoke(cli, ["--dry-run", "do", "databases", "resize", "pgcluster1",
                                      "db-s-2vcpu-4gb", "--yes"])
    assert "[dry-run]" in result.output and dbs.called("resize") == []


# ── SDK-3: pools ────────────────────────────────────────────────────────────────
POOLS = {"limit": 22, "reserved": 20, "left": 2, "pools": [
    {"name": "leadsprod-pool", "db": "leadsprod", "user": "adsapp", "size": 12, "mode": "transaction",
     "uri": "postgresql://adsapp:{PASSWORD}@h:25061/leadsprod-pool?sslmode=require",
     "used_by": [{"client_id": "c1", "client_name": "leads"}]},
    {"name": "crawlerapp-pool", "db": "crawlerappprod", "user": "doadmin", "size": 8,
     "mode": "transaction", "used_by": []}]}


def test_pools_prints_the_arithmetic_and_who_uses_each(monkeypatch):
    _patch(monkeypatch, FakeDatabases(pools=POOLS))
    result = run(["pools", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "20 connection(s) reserved" in result.output and "2 left" in result.output
    assert "leads" in result.output


def test_pools_reports_no_pools(monkeypatch):
    _patch(monkeypatch, FakeDatabases(pools={"limit": 22, "reserved": 0, "left": 22, "pools": []}))
    assert "No connection pools" in run(["pools", "pgcluster1"]).output


def test_pool_create_sends_the_body_and_keeps_the_password_out_of_the_terminal(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    dbs = _patch(monkeypatch, FakeDatabases(create_pool={
        "pool": {"name": "leadsprod-pool", "uri": "postgresql://adsapp:{PASSWORD}@h:25061/leadsprod-pool"},
        "uri_shown_once": "postgresql://adsapp:s3cret@h:25061/leadsprod-pool"}))
    result = run(["pool-create", "pgcluster1", "--name", "leadsprod-pool", "--db", "leadsprod",
                  "--user", "adsapp", "--size", "12", "--yes"])
    assert result.exit_code == 0, result.output
    assert dbs.called("create_pool") == [(("abc-123",), {"name": "leadsprod-pool", "db": "leadsprod",
                                                         "user": "adsapp", "size": 12,
                                                         "mode": "transaction",
                                                         "confirm_name": "pgcluster1"})]
    assert "s3cret" not in result.output
    saved = tmp_path / "leadsprod-pool.uri"
    assert "s3cret" in saved.read_text()
    assert stat.S_IMODE(os.stat(saved).st_mode) == 0o600


def test_pool_create_rejects_an_unknown_mode(monkeypatch):
    _patch(monkeypatch, FakeDatabases())
    result = run(["pool-create", "pgcluster1", "--name", "p", "--db", "d", "--user", "u",
                  "--size", "4", "--mode", "sessionn"])
    assert result.exit_code != 0


def test_pool_delete_requires_the_pool_name(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases())
    result = run(["pool-delete", "pgcluster1", "leadsprod-pool"], input="n\n")
    assert result.exit_code != 0 and dbs.called("delete_pool") == []
    result = run(["pool-delete", "pgcluster1", "leadsprod-pool"], input="leadsprod-pool\n")
    assert result.exit_code == 0, result.output
    assert dbs.called("delete_pool") == [(("abc-123", "leadsprod-pool"),
                                          {"confirm_name": "leadsprod-pool", "force": False})]


def test_pool_delete_in_use_lists_the_clients_and_needs_force(monkeypatch):
    in_use = OperationsError("leads uses this pool", status_code=409,
                             payload={"data": {"used_by": [{"client_name": "leads"}]}})
    dbs = _patch(monkeypatch, FakeDatabases(delete_pool=in_use))
    result = run(["pool-delete", "pgcluster1", "leadsprod-pool", "--yes"])
    assert result.exit_code != 0
    assert "used by leads" in result.output and "--force" in result.output
    assert len(dbs.called("delete_pool")) == 1


def test_pool_delete_force(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases())
    assert run(["pool-delete", "pgcluster1", "p", "--yes", "--force"]).exit_code == 0
    assert dbs.called("delete_pool")[0][1] == {"confirm_name": "p", "force": True}


def test_connections_reads_now_and_the_limit(monkeypatch):
    _patch(monkeypatch, FakeDatabases(health={**HEALTH, "connections": {"now": 21, "limit": 22,
                                                                         "level": "err"}}))
    result = run(["connections", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "21 of 22" in result.output and "over 90%" in result.output


def test_connections_never_reports_zero_when_there_is_no_reading(monkeypatch):
    _patch(monkeypatch, FakeDatabases(health={**HEALTH, "connections": None}))
    result = run(["connections", "pgcluster1"])
    assert result.exit_code == 0
    assert "could not read the connection count" in result.output and "free" not in result.output


# ── SDK-4 is above (alerts). SDK-5: settings, set, trusted sources ──────────────
SETTINGS = {"maintenance": {"day": "sunday", "hour": "03:00", "pending": False},
            "trusted_sources": [{"type": "ip_addr", "value": "192.0.2.1", "label": ""}],
            "autoscale": {"enabled": False, "threshold_percent": 80, "increment_gib": 10},
            "engine_settings": {"statement_timeout": 0}, "version": "18", "tags": ["prod"],
            "project": None, "shared": False}


def test_settings_prints_them(monkeypatch):
    _patch(monkeypatch, FakeDatabases(settings=SETTINGS))
    result = run(["settings", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "sunday 03:00" in result.output and "192.0.2.1" in result.output
    assert "statement_timeout = 0" in result.output


def test_set_sends_maintenance_and_autoscale_with_the_name(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(update_settings={"changed": [
        {"field": "maintenance", "before": {"day": "sunday"}, "after": {"day": "monday"}}]}))
    result = run(["set", "pgcluster1", "--maintenance", "mon 04:30", "--autoscale", "on",
                  "--setting", "statement_timeout=30000", "--yes"])
    assert result.exit_code == 0, result.output
    assert dbs.called("update_settings") == [(("abc-123",), {
        "confirm_name": "pgcluster1", "maintenance": {"day": "monday", "hour": "04:30"},
        "autoscale": {"enabled": True}, "engine_settings": {"statement_timeout": 30000}})]
    assert "maintenance:" in result.output


def test_set_refuses_a_bad_maintenance_window(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases())
    assert run(["set", "pgcluster1", "--maintenance", "someday", "--yes"]).exit_code != 0
    assert dbs.calls == []


def test_empty_firewall_explains_it_is_unrestricted(monkeypatch):
    _patch(monkeypatch, FakeDatabases(settings={**SETTINGS, "trusted_sources": []}))
    assert "not restricted by source" in run(["firewall", "pgcluster1"]).output


def test_allow_droplet_is_read_modify_write_through_settings(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(settings=SETTINGS))
    result = run(["allow-droplet", "pgcluster1", "--droplet", "web-1", "--yes"])
    assert result.exit_code == 0, result.output
    (args, kw), = dbs.called("update_settings")
    assert kw == {"confirm_name": "pgcluster1", "trusted_sources": [
        {"type": "ip_addr", "value": "192.0.2.1"}, {"type": "droplet", "value": "594034940"}]}


def test_allow_droplet_asks_for_the_cluster_name(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(settings=SETTINGS))
    result = run(["allow-droplet", "pgcluster1", "--droplet", "594034940"], input="no\n")
    assert result.exit_code != 0 and dbs.called("update_settings") == []


def test_allow_droplet_is_idempotent_and_warns_on_first_rule(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(settings={**SETTINGS, "trusted_sources": [
        {"type": "droplet", "value": "594034940", "label": "web-1"}]}))
    assert "already a trusted source" in run(["allow-droplet", "pgcluster1", "--droplet", "web-1"]).output
    assert dbs.called("update_settings") == []
    _patch(monkeypatch, FakeDatabases(settings={**SETTINGS, "trusted_sources": []}))
    assert "BLOCK every other client" in run(["allow-droplet", "pgcluster1", "--droplet", "web-1",
                                              "--yes"]).output


def test_allow_droplet_unknown_name(monkeypatch):
    _patch(monkeypatch, FakeDatabases(settings=SETTINGS), FakeMachines([]))
    result = run(["allow-droplet", "pgcluster1", "--droplet", "nope", "--yes"])
    assert result.exit_code != 0 and "No droplet named 'nope'" in result.output


def test_allow_droplet_dry_run_writes_nothing(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(settings=SETTINGS))
    result = CliRunner().invoke(cli, ["--dry-run", "do", "databases", "allow-droplet", "pgcluster1",
                                      "--droplet", "web-1"])
    assert "[dry-run]" in result.output and dbs.called("update_settings") == []


def test_deny_droplet_removes_only_that_source_by_its_label(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(settings={**SETTINGS, "trusted_sources": [
        {"type": "droplet", "value": "594034940", "label": "web-1"},
        {"type": "ip_addr", "value": "192.0.2.1", "label": ""}]}), FakeMachines([]))
    result = run(["deny-droplet", "pgcluster1", "--droplet", "web-1", "--yes"])
    assert result.exit_code == 0, result.output
    assert dbs.called("update_settings")[0][1]["trusted_sources"] == [{"type": "ip_addr",
                                                                       "value": "192.0.2.1"}]


def test_deny_droplet_noop_when_absent(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(settings=SETTINGS))
    assert "Nothing to do" in run(["deny-droplet", "pgcluster1", "--droplet", "web-1", "--yes"]).output
    assert dbs.called("update_settings") == []


# ── SDK-6: users, user-create, user-rotate, uri ─────────────────────────────────
USERS = {"users": [{"name": "doadmin", "role": "primary",
                    "used_by": [{"client_id": "c9", "client_name": "legacy-reports"}]},
                   {"name": "app_user", "role": "normal", "used_by": []}]}
PLAN = {"shape": "A", "owners": {"database": "doadmin", "schema": "doadmin", "tables": {"app": 14}},
        "owner_role": "app", "statements": ['GRANT "app" TO "new_user"'], "note": "tables belong to app"}
MADE = {"user": "new_user", "shape": "A", "statements_run": 1,
        "probes": {"select": "pass", "create_table": "pass", "alter_table": "pass",
                   "alembic_version": "none"},
        "password_shown_once": "s3cret-pw"}


def test_users_lists_them_without_passwords(monkeypatch):
    _patch(monkeypatch, FakeDatabases(users=USERS))
    result = run(["users", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "app_user" in result.output and "legacy-reports" in result.output


def test_user_create_plans_shows_confirms_creates_and_writes_the_password(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    dbs = _patch(monkeypatch, FakeDatabases(plan_user=PLAN, create_user=MADE))
    result = run(["user-create", "pgcluster1", "--name", "new_user", "--db", "app"], input="pgcluster1\n")
    assert result.exit_code == 0, result.output
    assert "shape A" in result.output and 'GRANT "app" TO "new_user";' in result.output
    assert dbs.called("plan_user") == [(("abc-123",), {"name": "new_user", "db": "app"})]
    assert dbs.called("create_user") == [(("abc-123", "new_user"), {
        "db": "app", "plan_shape": "A", "confirm_name": "pgcluster1", "via": "cli"})]
    assert "probe alter_table" in result.output
    assert "s3cret-pw" not in result.output
    saved = tmp_path / "new_user.password"
    assert saved.read_text().strip() == "s3cret-pw"
    assert stat.S_IMODE(os.stat(saved).st_mode) == 0o600


def test_user_create_stops_when_the_name_is_not_typed(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    dbs = _patch(monkeypatch, FakeDatabases(plan_user=PLAN, create_user=MADE))
    result = run(["user-create", "pgcluster1", "--name", "new_user", "--db", "app"], input="\n")
    assert result.exit_code != 0 and dbs.called("create_user") == []


def test_user_create_fails_when_a_probe_fails(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    failed = {**MADE, "probes": {**MADE["probes"], "alter_table": "fail: must be owner of table x"}}
    _patch(monkeypatch, FakeDatabases(plan_user=PLAN, create_user=failed))
    result = run(["user-create", "pgcluster1", "--name", "new_user", "--db", "app", "--yes"])
    assert result.exit_code != 0
    assert "fail: must be owner" in result.output and "alter_table" in result.output
    assert (tmp_path / "new_user.password").exists()  # the user exists: keep its password


def test_user_create_keeps_the_old_options_working(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    _patch(monkeypatch, FakeDatabases(plan_user=PLAN, create_user=MADE))
    result = run(["user-create", "pgcluster1", "--name", "new_user", "--db", "app",
                  "--owner-role", "other", "--show-password", "--yes"])
    assert result.exit_code == 0, result.output
    assert "--owner-role other ignored" in result.output and "s3cret-pw" not in result.output


def test_user_create_on_valkey_is_the_plain_create(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    dbs = _patch(monkeypatch, FakeDatabases(
        clusters=[{**CLUSTER, "engine": "valkey"}],
        add_user={"user": {"name": "cache_user", "password": "pw-1"}}))
    result = run(["user-create", "pgcluster1", "--name", "cache_user", "--db", "0"])
    assert result.exit_code == 0, result.output
    assert dbs.called("add_user") == [(("abc-123", "cache_user"), {})]
    assert dbs.called("plan_user") == [] and "pw-1" not in result.output


def test_user_rotate_says_who_connects_and_needs_the_user_name(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    dbs = _patch(monkeypatch, FakeDatabases(users=USERS, rotate_password={
        "user": "app_user", "password_shown_once": "new-pw", "used_by": []}))
    refused = run(["user-rotate", "pgcluster1", "app_user"], input="nope\n")
    assert refused.exit_code != 0 and dbs.called("rotate_password") == []
    result = run(["user-rotate", "pgcluster1", "app_user"], input="app_user\n")
    assert result.exit_code == 0, result.output
    assert dbs.called("rotate_password") == [(("abc-123", "app_user"), {
        "confirm": "app_user", "confirm_name": "pgcluster1", "via": "cli"})]
    assert "new-pw" not in result.output and (tmp_path / "app_user.password").read_text().strip() == "new-pw"


def test_user_rotate_doadmin_needs_confirm_doadmin(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    dbs = _patch(monkeypatch, FakeDatabases(users=USERS, rotate_password={
        "user": "doadmin", "password_shown_once": "pw", "used_by": [{"client_name": "legacy-reports"}]}))
    refused = run(["user-rotate", "pgcluster1", "doadmin"], input="doadmin\n")
    assert refused.exit_code != 0 and "--confirm doadmin" in refused.output
    assert "legacy-reports" in refused.output  # who connects is printed first
    assert dbs.called("rotate_password") == []
    result = run(["user-rotate", "pgcluster1", "doadmin", "--confirm", "doadmin"])
    assert result.exit_code == 0, result.output
    assert dbs.called("rotate_password")[0][1]["confirm"] == "doadmin"


CONN = {"connection": {"host": "db.example.com", "port": 25060, "ssl": True, "engine": "pg"},
        "users": [{"name": "doadmin", "role": "primary"}], "databases": [{"name": "defaultdb"},
                                                                         {"name": "app"}]}


def test_uri_keeps_the_placeholder_without_show_password(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(connection_info=CONN))
    result = run(["uri", "pgcluster1", "--db", "app", "--user", "app_user"])
    assert result.exit_code == 0, result.output
    assert "postgresql://app_user:{PASSWORD}@db.example.com:25060/app?sslmode=require" in result.output
    assert dbs.called("reveal_password") == []


def test_uri_show_password_reveals_one_user_through_operations_do(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(connection_info=CONN, reveal_password={
        "user": "app_user", "password": "pw9", "uri": "x"}))
    result = run(["uri", "pgcluster1", "--db", "app", "--user", "app_user", "--show-password"])
    assert result.exit_code == 0, result.output
    assert "postgresql://app_user:pw9@db.example.com:25060/app" in result.output
    assert dbs.called("reveal_password") == [(("abc-123", "app_user"),
                                              {"confirm": "app_user", "via": "cli", "db": "app"})]


def test_uri_show_password_for_doadmin_needs_confirm(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(connection_info=CONN, reveal_password={"password": "x"}))
    refused = run(["uri", "pgcluster1", "--db", "app", "--user", "doadmin", "--show-password"])
    assert refused.exit_code != 0 and "--confirm doadmin" in refused.output
    assert dbs.calls == []
    ok = run(["uri", "pgcluster1", "--db", "app", "--user", "doadmin", "--show-password",
              "--confirm", "doadmin"])
    assert ok.exit_code == 0 and dbs.called("reveal_password")[0][1]["confirm"] == "doadmin"


def test_uri_for_a_pool_uses_its_port_and_name(monkeypatch):
    _patch(monkeypatch, FakeDatabases(connection_info=CONN, pools={"pools": [
        {"name": "app-pool", "db": "app", "host": "db.example.com", "port": 25061}]}))
    result = run(["uri", "pgcluster1", "--db", "app", "--user", "u", "--pool", "app-pool"])
    assert ":25061/app-pool?" in result.output


# ── SDK-7: everything else moved too ────────────────────────────────────────────
def test_dbs_lists_the_databases_from_connection_info(monkeypatch):
    _patch(monkeypatch, FakeDatabases(connection_info=CONN))
    result = run(["dbs", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "defaultdb" in result.output and "2 database(s)" in result.output


def test_db_create_is_idempotent_and_creates_through_operations_do(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(connection_info=CONN, create_db={"db": {"name": "new"}}))
    assert "already exists" in run(["db-create", "pgcluster1", "app"]).output
    assert dbs.called("create_db") == []
    assert run(["db-create", "pgcluster1", "new"]).exit_code == 0
    assert dbs.called("create_db") == [(("abc-123", "new"), {})]


def test_grant_owner_prints_without_execute(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases())
    result = run(["grant-owner", "pgcluster1", "--db", "app", "--user", "u"])
    assert result.exit_code == 0
    assert 'ALTER DATABASE "app" OWNER TO "u";' in result.output
    assert dbs.called("reveal_password") == []


def test_grant_owner_execute_needs_confirm_doadmin_and_reveals_through_operations_do(monkeypatch):
    dbs = _patch(monkeypatch, FakeDatabases(connection_info=CONN, reveal_password={"password": "Zq9pw"}))
    refused = run(["grant-owner", "pgcluster1", "--db", "app", "--user", "u", "--execute", "--yes"])
    assert refused.exit_code != 0 and "--confirm doadmin" in refused.output
    assert dbs.called("reveal_password") == []

    seen = {}

    class Proc:
        returncode, stdout, stderr = 0, "GRANT", ""

    def fake_run(args, env, **kw):
        seen["args"], seen["pw"] = args, env.get("PGPASSWORD")
        return Proc()

    import subprocess
    from operations.commands import db_backup
    monkeypatch.setattr(db_backup, "require_pg_tool", lambda name: "/usr/bin/psql")
    monkeypatch.setattr(subprocess, "run", fake_run)
    result = run(["grant-owner", "pgcluster1", "--db", "app", "--user", "u", "--execute",
                  "--confirm", "doadmin", "--yes"])
    assert result.exit_code == 0, result.output
    assert dbs.called("reveal_password") == [(("abc-123", "doadmin"),
                                              {"confirm": "doadmin", "via": "cli", "db": "app"})]
    assert seen["pw"] == "Zq9pw" and "Zq9pw" not in " ".join(seen["args"])


def test_events_lists_them(monkeypatch):
    _patch(monkeypatch, FakeDatabases(events={"events": [
        {"id": "e1", "type": "cluster_maintenance_perform", "created_at": "2026-12-13T03:12:00Z",
         "description": "Maintenance ran"}]}))
    assert "Maintenance ran" in run(["events", "pgcluster1"]).output


# ── pool audit ──────────────────────────────────────────────────────────────────
from operations.commands import pool_audit as pa_cmd  # noqa: E402


def test_pool_audit_classifies_by_port():
    assert pa_cmd._classify("host:25061/leadsprod-pool", "25061") == "pooled"
    assert pa_cmd._classify("host:25060/leadsprod", "25061") == "DIRECT"


class _FakeSSH:
    def __init__(self, out):
        self.out = out

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, cmd, stream=True):
        return 0, self.out, ""


def _patch_ssh(monkeypatch, out):
    monkeypatch.setattr(pa_cmd, "SSHConnection", lambda **kw: _FakeSSH(out))
    monkeypatch.setattr(pa_cmd, "load_private_key", lambda cfg: None)


def _rc_file(tmp_path):
    rc = tmp_path / "t.operationsdorc"
    rc.write_text("[DEFAULT]\nROOT_DOMAIN=example.com\n\n"
                  "[production]\nDROPLET_IP=10.255.255.1\nDROPLET_USER=root\n"
                  "DROPLET_PASSWORD=pw\nDEPLOY_PATH=/opt/app\n")
    return str(rc)


def test_pool_audit_fails_when_a_container_is_still_direct(monkeypatch, tmp_path):
    """An env change only reaches a container that was RECREATED — this is the guard."""
    _patch_ssh(monkeypatch, "backend host:25061/leadsprod-pool\nworker host:25060/leadsprod\n")
    result = CliRunner().invoke(
        cli, ["-c", _rc_file(tmp_path), "-t", "production", "db", "pool-audit"])
    assert result.exit_code == 1, result.output
    assert "still connect DIRECTLY" in result.output
    assert "worker" in result.output


def test_pool_audit_passes_when_everything_is_pooled(monkeypatch, tmp_path):
    _patch_ssh(monkeypatch,
               "backend host:25061/leadsprod-pool\nworker host:25061/leadsprod-pool\n")
    result = CliRunner().invoke(
        cli, ["-c", _rc_file(tmp_path), "-t", "production", "db", "pool-audit"])
    assert result.exit_code == 0, result.output
    assert "All 2 container(s) go through the pool" in result.output


def test_pool_audit_never_returns_the_password(monkeypatch):
    """The probe strips credentials on the droplet, before they cross the wire."""
    assert "@" in pa_cmd.PROBE and "sed -E 's#^[a-z+]+://[^@]*@##'" in pa_cmd.PROBE


