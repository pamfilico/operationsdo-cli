"""Tests for `operationsdo do databases` — managed database / trusted-source commands."""

import click
import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import databases as db_cmd
from operations.commands.databases import _find_droplet_id


class FakeClient:
    def __init__(self, rules=None, droplets=None):
        self.rules = list(rules or [])
        self.droplets = droplets if droplets is not None else [
            {"id": 594034940, "name": "web-1"},
        ]
        self.puts = []

    def get(self, path, params=None):
        if path.endswith("/firewall"):
            return {"rules": self.rules}
        return {}

    def put(self, path, body=None):
        self.puts.append((path, body))
        return {}

    def paginate(self, path, key, params=None):
        return self.droplets if key == "droplets" else []


def _patch(monkeypatch, client):
    monkeypatch.setattr(db_cmd, "client_from_ctx", lambda ctx: client)


# ── droplet reference resolution ────────────────────────────────────────────────
def test_numeric_reference_passes_through():
    assert _find_droplet_id(FakeClient(), "12345") == "12345"


def test_name_resolves_to_id():
    assert _find_droplet_id(FakeClient(), "web-1") == "594034940"


def test_unknown_name_raises():
    with pytest.raises(click.ClickException, match="No droplet named"):
        _find_droplet_id(FakeClient(), "nope")


def test_ambiguous_name_raises():
    client = FakeClient(droplets=[{"id": 1, "name": "dup"}, {"id": 2, "name": "dup"}])
    with pytest.raises(click.ClickException, match="Several droplets"):
        _find_droplet_id(client, "dup")


# ── firewall display ────────────────────────────────────────────────────────────
def test_empty_firewall_explains_it_is_unrestricted(monkeypatch):
    _patch(monkeypatch, FakeClient(rules=[]))
    res = CliRunner().invoke(cli, ["db", "firewall", "c1"])
    assert "not restricted by source" in res.output


def test_firewall_lists_rules(monkeypatch):
    _patch(monkeypatch, FakeClient(rules=[{"type": "droplet", "value": "1", "uuid": "u1"}]))
    res = CliRunner().invoke(cli, ["db", "firewall", "c1"])
    assert "droplet" in res.output and "u1" in res.output


# ── allow-droplet is read-modify-write, never a bare overwrite ─────────────────
def test_allow_droplet_preserves_existing_rules(monkeypatch):
    client = FakeClient(rules=[{"type": "ip_addr", "value": "1.2.3.4"}])
    _patch(monkeypatch, client)
    res = CliRunner().invoke(cli, ["db", "allow-droplet", "c1", "--droplet", "web-1", "--yes"])
    assert res.exit_code == 0, res.output
    _, body = client.puts[0]
    assert {"type": "ip_addr", "value": "1.2.3.4"} in body["rules"]
    assert {"type": "droplet", "value": "594034940"} in body["rules"]


def test_allow_droplet_is_idempotent(monkeypatch):
    client = FakeClient(rules=[{"type": "droplet", "value": "594034940"}])
    _patch(monkeypatch, client)
    res = CliRunner().invoke(cli, ["db", "allow-droplet", "c1", "--droplet", "web-1", "--yes"])
    assert "already a trusted source" in res.output
    assert client.puts == []


def test_allow_droplet_warns_when_switching_to_allowlist(monkeypatch):
    _patch(monkeypatch, FakeClient(rules=[]))
    res = CliRunner().invoke(cli, ["db", "allow-droplet", "c1", "--droplet", "web-1", "--yes"])
    assert "BLOCK every other client" in res.output


def test_allow_droplet_dry_run_writes_nothing(monkeypatch):
    client = FakeClient(rules=[])
    _patch(monkeypatch, client)
    res = CliRunner().invoke(cli, ["--dry-run", "db", "allow-droplet", "c1", "--droplet", "web-1"])
    assert "[dry-run]" in res.output
    assert client.puts == []


# ── deny-droplet ────────────────────────────────────────────────────────────────
def test_deny_droplet_removes_only_that_rule(monkeypatch):
    client = FakeClient(rules=[
        {"type": "droplet", "value": "594034940"},
        {"type": "ip_addr", "value": "1.2.3.4"},
    ])
    _patch(monkeypatch, client)
    res = CliRunner().invoke(cli, ["db", "deny-droplet", "c1", "--droplet", "web-1", "--yes"])
    assert res.exit_code == 0, res.output
    _, body = client.puts[0]
    assert body["rules"] == [{"type": "ip_addr", "value": "1.2.3.4"}]


def test_deny_droplet_noop_when_absent(monkeypatch):
    client = FakeClient(rules=[{"type": "ip_addr", "value": "1.2.3.4"}])
    _patch(monkeypatch, client)
    res = CliRunner().invoke(cli, ["db", "deny-droplet", "c1", "--droplet", "web-1", "--yes"])
    assert "Nothing to do" in res.output
    assert client.puts == []


# ── connection pools ────────────────────────────────────────────────────────────
class FakePoolClient:
    """Cluster with pools. Records posts/deletes so the commands can be asserted on."""

    def __init__(self, pools=None):
        self.pools = list(pools or [])
        self.posts = []
        self.deletes = []

    def paginate(self, path, key, params=None):
        if key == "databases":
            return [{"id": "abc-123", "name": "pgcluster1", "size": "db-s-1vcpu-2gb",
                     "num_nodes": 1,
                     "connection": {"host": "db.example.com", "port": 25060}}]
        return []

    def get(self, path, params=None):
        if path.endswith("/pools"):
            return {"pools": self.pools}
        return {}

    def post(self, path, body=None):
        self.posts.append((path, body))
        return {"pool": dict(body or {}, connection={"uri": "postgresql://u:p@db:25061/pool"})}

    def delete(self, path):
        self.deletes.append(path)
        return {}


def test_pools_reports_no_pools_and_says_what_that_means(monkeypatch):
    client = FakePoolClient(pools=[])
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, ["db", "pools", "pgcluster1"])
    assert result.exit_code == 0
    assert "No connection pools" in result.output


def test_pools_totals_what_the_pools_reserve(monkeypatch):
    client = FakePoolClient(pools=[
        {"name": "leadsprod-pool", "db": "leadsprod", "user": "adsapp",
         "mode": "transaction", "size": 12, "connection": {}},
        {"name": "crawlerapp-pool", "db": "crawlerappprod", "user": "doadmin",
         "mode": "transaction", "size": 8, "connection": {}},
    ])
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, ["db", "pools", "pgcluster1"])
    assert result.exit_code == 0
    # 12 + 8 — the point of the command is the arithmetic against the cluster limit.
    assert "20 connection(s) reserved" in result.output


def test_pool_create_posts_the_expected_body(monkeypatch):
    client = FakePoolClient()
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, [
        "db", "pool-create", "pgcluster1", "--name", "leadsprod-pool",
        "--db", "leadsprod", "--user", "adsapp", "--size", "12",
    ])
    assert result.exit_code == 0, result.output
    path, body = client.posts[0]
    assert path == "/databases/abc-123/pools"
    # transaction is the default because it is the only mode that saves connections.
    assert body == {"name": "leadsprod-pool", "mode": "transaction", "size": 12,
                    "db": "leadsprod", "user": "adsapp"}


def test_pool_create_rejects_an_unknown_mode(monkeypatch):
    _patch(monkeypatch, FakePoolClient())
    result = CliRunner().invoke(cli, [
        "db", "pool-create", "pgcluster1", "--name", "p", "--db", "d",
        "--user", "u", "--size", "4", "--mode", "sessionn",
    ])
    assert result.exit_code != 0


def test_pool_delete_requires_confirmation(monkeypatch):
    client = FakePoolClient()
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, ["db", "pool-delete", "pgcluster1", "leadsprod-pool"],
                                input="n\n")
    assert result.exit_code != 0
    assert client.deletes == []


def test_pool_delete_with_yes_skips_the_prompt(monkeypatch):
    client = FakePoolClient()
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, ["db", "pool-delete", "pgcluster1", "leadsprod-pool", "--yes"])
    assert result.exit_code == 0, result.output
    assert client.deletes == ["/databases/abc-123/pools/leadsprod-pool"]


# DigitalOcean exposes no max_connections field or metric; it is derived from the plan slug.
# Verified against the real cluster: db-s-1vcpu-2gb reports SHOW max_connections = 50.
def test_connection_limit_derived_from_plan_slug():
    assert db_cmd._connection_limit("db-s-1vcpu-2gb") == (50, 47)
    assert db_cmd._connection_limit("db-s-2vcpu-4gb") == (100, 97)


def test_connection_limit_unknown_slug_is_not_guessed():
    assert db_cmd._connection_limit("weird-plan") == (None, None)


def _metrics_for(per_db):
    """Shape the exporter actually returns: datname-labelled conn counts."""
    return {
        "postgresql_pg_stat_activity_conn_count": {
            f'cloud="x",datname="{d}",host="h"': float(v) for d, v in per_db.items()
        },
        "postgresql_pg_stat_activity_active_conn_count": {
            f'cloud="x",datname="{d}",host="h"': 1.0 for d in per_db
        },
        "postgresql_pg_stat_activity_idle_conn_count": {
            f'cloud="x",datname="{d}",host="h"': float(v) - 1 for d, v in per_db.items()
        },
    }


def test_connections_lists_databases_biggest_first(monkeypatch):
    client = FakePoolClient()
    _patch(monkeypatch, client)
    monkeypatch.setattr(db_cmd, "_scrape_dbaas_prometheus",
                        lambda c, h: _metrics_for({"leadsprod": 19, "crawlerappprod": 5}))
    result = CliRunner().invoke(cli, ["db", "connections", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert result.output.index("leadsprod") < result.output.index("crawlerappprod")
    assert "24" in result.output  # 19 + 5 in use


def test_connections_warns_when_near_the_cluster_limit(monkeypatch):
    client = FakePoolClient()
    _patch(monkeypatch, client)
    # 44 of 47 usable on a 2GB plan — other databases are about to start failing.
    monkeypatch.setattr(db_cmd, "_scrape_dbaas_prometheus",
                        lambda c, h: _metrics_for({"leadsprod": 30, "crawlerappprod": 14}))
    result = CliRunner().invoke(cli, ["db", "connections", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "over 90%" in result.output


def test_connections_quiet_when_there_is_headroom(monkeypatch):
    client = FakePoolClient()
    _patch(monkeypatch, client)
    monkeypatch.setattr(db_cmd, "_scrape_dbaas_prometheus",
                        lambda c, h: _metrics_for({"leadsprod": 10}))
    result = CliRunner().invoke(cli, ["db", "connections", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "over 90%" not in result.output


def test_connections_never_reports_zero_when_the_scrape_had_no_metrics(monkeypatch):
    """DO publishes pg_stat_activity on a slower cycle than the scrape.

    Reporting "0 in use / 47 free" from a scrape that simply did not carry the family reads as
    plenty of headroom at exactly the moment someone is checking whether they ran out.
    """
    client = FakePoolClient()
    _patch(monkeypatch, client)
    monkeypatch.setattr(db_cmd.time, "sleep", lambda *_: None)
    monkeypatch.setattr(db_cmd, "_scrape_dbaas_prometheus", lambda c, h: {})
    result = CliRunner().invoke(cli, ["db", "connections", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "not in this scrape" in result.output
    assert "free" not in result.output
    assert "used by databases" not in result.output


def test_connections_retries_before_giving_up(monkeypatch):
    """The family is intermittent, so one empty scrape must not be taken as the answer."""
    client = FakePoolClient()
    _patch(monkeypatch, client)
    monkeypatch.setattr(db_cmd.time, "sleep", lambda *_: None)
    calls = {"n": 0}

    def flaky(_client, _host):
        calls["n"] += 1
        return _metrics_for({"leadsprod": 19}) if calls["n"] == 3 else {}

    monkeypatch.setattr(db_cmd, "_scrape_dbaas_prometheus", flaky)
    result = CliRunner().invoke(cli, ["db", "connections", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert calls["n"] == 3
    assert "leadsprod" in result.output


# ── database users ──────────────────────────────────────────────────────────────
class FakeUserClient(FakePoolClient):
    def __init__(self, users=None):
        super().__init__()
        self.users = list(users or [])

    def get(self, path, params=None):
        if path.endswith("/users"):
            return {"users": self.users}
        return super().get(path, params)

    def post(self, path, body=None):
        self.posts.append((path, body))
        return {"user": {"name": (body or {}).get("name"), "role": "normal", "password": "s3cret"}}


def test_user_create_makes_the_user_and_prints_ordered_grants(monkeypatch):
    client = FakeUserClient()
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, [
        "db", "user-create", "pgcluster1", "--name", "adsapp_core",
        "--db", "leadsprod", "--owner-role", "adsapp",
    ])
    assert result.exit_code == 0, result.output
    assert client.posts[0] == ("/databases/abc-123/users", {"name": "adsapp_core"})
    # Membership of the owning role is what makes ALTER TABLE work; GRANT ALL never would.
    assert 'GRANT "adsapp" TO "adsapp_core";' in result.output


def test_user_create_does_not_leak_the_password_by_default(monkeypatch):
    client = FakeUserClient()
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, [
        "db", "user-create", "pgcluster1", "--name", "u", "--db", "d", "--owner-role", "o",
    ])
    assert "s3cret" not in result.output
    result = CliRunner().invoke(cli, [
        "db", "user-create", "pgcluster1", "--name", "u", "--db", "d", "--owner-role", "o",
        "--show-password",
    ])
    assert "s3cret" in result.output


def test_reassign_creates_a_group_role_instead_of_joining_the_admin(monkeypatch):
    """Joining doadmin would hand the app CREATEROLE/CREATEDB over the whole cluster."""
    client = FakeUserClient()
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, [
        "db", "user-create", "pgcluster1", "--name", "adsapp_crawlerapp",
        "--db", "crawlerappprod", "--owner-role", "crawlerapp_owner", "--reassign",
    ])
    assert result.exit_code == 0, result.output
    assert 'CREATE ROLE "crawlerapp_owner" NOLOGIN;' in result.output
    assert 'GRANT "doadmin"' not in result.output


def test_grant_order_puts_schema_create_before_ownership_transfer():
    """ALTER TABLE ... OWNER TO fails with 'permission denied for schema public' otherwise."""
    sql = db_cmd._grant_sql("u", "d", "grp", reassign=True)
    create_on_schema = next(i for i, s in enumerate(sql) if "CREATE ON SCHEMA" in s)
    membership = next(i for i, s in enumerate(sql) if "TO CURRENT_USER" in s)
    alter = next(i for i, s in enumerate(sql) if "OWNER TO" in s)
    assert create_on_schema < alter and membership < alter


def test_users_lists_them(monkeypatch):
    client = FakeUserClient(users=[{"name": "doadmin", "role": "primary"},
                                   {"name": "adsapp_core", "role": "normal"}])
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, ["db", "users", "pgcluster1"])
    assert result.exit_code == 0, result.output
    assert "adsapp_core" in result.output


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


# ── the metrics scrape verifies TLS against the cluster's own CA ───────────────
def test_metrics_scrape_verifies_against_the_cluster_ca(monkeypatch):
    import base64 as _b64
    seen = {}

    class C:
        def get(self, path):
            if path == "/databases/metrics/credentials":
                return {"credentials": {"basic_auth_username": "u", "basic_auth_password": "p"}}
            assert path == "/databases/c1/ca"
            return {"ca": {"certificate": _b64.b64encode(b"-----BEGIN CERTIFICATE-----\n").decode()}}

        def paginate(self, path, key):
            return [{"id": "c1", "connection": {"host": "db.example.com"}}]

    class R:
        status_code, text = 200, 'pg_up{a="b"} 1\n'

    def fake_get(url, auth, timeout, verify):
        seen["verify"] = verify
        assert open(verify, "rb").read().startswith(b"-----BEGIN CERTIFICATE")
        return R()

    monkeypatch.delenv("OPERATIONSDO_DB_METRICS_INSECURE", raising=False)
    monkeypatch.setattr(db_cmd.requests, "get", fake_get)
    assert db_cmd._scrape_dbaas_prometheus(C(), "db.example.com") == {"pg_up": {'a="b"': 1.0}}
    assert seen["verify"] not in (False, True)          # a CA file, never "skip"
    import os as _os
    assert not _os.path.exists(seen["verify"])          # temp CA removed afterwards
