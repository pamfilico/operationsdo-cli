"""Tests for `operationsdo do redis` — managed Redis / Valkey clusters.

The behaviour worth pinning down is what happens when the node does NOT publish
a metric this tool hoped for. DigitalOcean does not promise a stable telegraf
field set, so the contract is: show `?`, never a number nobody measured.
"""

import json

import click
import pytest
from click.testing import CliRunner

from operations.commands import redis as redis_cmd
from operations.commands.redis import _first, _human_bytes, _resolve_redis, redis_group


class FakeClient:
    def __init__(self, clusters=None, eviction="allkeys-lru"):
        self.clusters = clusters if clusters is not None else [
            {"id": "r-1", "name": "shopapp-redis", "engine": "redis",
             "size": "db-s-1vcpu-1gb", "region": "fra1", "status": "online",
             "connection": {"host": "redis.example.com", "port": 25061}},
            {"id": "p-1", "name": "shopappprod", "engine": "pg",
             "size": "db-s-1vcpu-1gb", "region": "fra1", "status": "online",
             "connection": {"host": "pg.example.com", "port": 25060}},
        ]
        self.eviction = eviction

    def paginate(self, path, key, params=None):
        return self.clusters if key == "databases" else []

    def get(self, path, params=None):
        if path.endswith("/eviction_policy"):
            return {"eviction_policy": self.eviction}
        return {}


def _run(monkeypatch, args, client=None, scrape=None):
    client = client or FakeClient()
    monkeypatch.setattr(redis_cmd, "client_from_ctx", lambda ctx: client)
    if scrape is not None:
        monkeypatch.setattr(redis_cmd, "_scrape_dbaas_prometheus", lambda c, h: scrape)
    return CliRunner().invoke(redis_group, args, obj={"config": {}, "dry_run": False})


# ── resolution ──────────────────────────────────────────────────────────────────
def test_resolves_a_redis_cluster_by_name():
    assert _resolve_redis(FakeClient(), "shopapp-redis")["id"] == "r-1"


def test_resolves_by_id():
    assert _resolve_redis(FakeClient(), "r-1")["name"] == "shopapp-redis"


def test_a_postgres_cluster_is_refused_with_the_right_command_to_use():
    """Silently scraping a Postgres node would report every field as `?`,
    which reads like a broken cluster rather than the wrong command."""
    with pytest.raises(click.ClickException, match="operationsdo do databases metrics"):
        _resolve_redis(FakeClient(), "shopappprod")


def test_unknown_cluster_lists_the_redis_ones():
    with pytest.raises(click.ClickException, match="shopapp-redis"):
        _resolve_redis(FakeClient(), "nope")


def test_valkey_counts_as_redis():
    client = FakeClient(clusters=[
        {"id": "v-1", "name": "cache", "engine": "valkey", "connection": {"host": "h"}},
    ])
    assert _resolve_redis(client, "cache")["engine"] == "valkey"


# ── list ────────────────────────────────────────────────────────────────────────
def test_list_shows_only_redis_and_valkey(monkeypatch):
    out = _run(monkeypatch, ["list"]).output
    assert "shopapp-redis" in out
    assert "shopappprod" not in out


def test_list_shows_the_eviction_policy(monkeypatch):
    assert "allkeys-lru" in _run(monkeypatch, ["list"]).output


def test_list_survives_an_eviction_policy_the_token_cannot_read(monkeypatch):
    """A read-scoped token can refuse one sub-resource; the list is still useful."""
    class Refusing(FakeClient):
        def get(self, path, params=None):
            raise click.ClickException("403")

    out = _run(monkeypatch, ["list"], client=Refusing()).output
    assert "shopapp-redis" in out


def test_list_says_so_when_there_are_none(monkeypatch):
    out = _run(monkeypatch, ["list"], client=FakeClient(clusters=[])).output
    assert "No Redis or Valkey clusters" in out


# ── metrics ─────────────────────────────────────────────────────────────────────
FULL_SCRAPE = {
    "redis_used_memory": {"": 800 * 1024 * 1024},
    "redis_maxmemory": {"": 1024 * 1024 * 1024},
    "redis_clients": {"": 42.0},
    "redis_keyspace_hits": {"": 900.0},
    "redis_keyspace_misses": {"": 100.0},
    "redis_evicted_keys": {"": 0.0},
    "redis_expired_keys": {"": 17.0},
    "redis_instantaneous_ops_per_sec": {"": 250.0},
    "cpu_usage_idle": {'cpu="cpu-total"': 95.0},
    "mem_used_percent": {"": 60.0},
}


def test_metrics_reports_memory_against_maxmemory(monkeypatch):
    out = _run(monkeypatch, ["metrics", "shopapp-redis"], scrape=FULL_SCRAPE).output
    assert "78.1%" in out          # 800MB of 1024MB
    assert "(elevated)" in out


def test_metrics_warns_loudly_near_the_memory_ceiling(monkeypatch):
    scrape = dict(FULL_SCRAPE, redis_used_memory={"": 1000 * 1024 * 1024})
    out = _run(monkeypatch, ["metrics", "shopapp-redis"], scrape=scrape).output
    assert "HIGH" in out and "refusing writes" in out


def test_metrics_computes_hit_rate_from_hits_and_misses(monkeypatch):
    out = _run(monkeypatch, ["metrics", "shopapp-redis"], scrape=FULL_SCRAPE).output
    assert "90.0%" in out


def test_metrics_flags_a_cache_that_is_barely_helping(monkeypatch):
    scrape = dict(FULL_SCRAPE, redis_keyspace_hits={"": 100.0},
                  redis_keyspace_misses={"": 900.0})
    out = _run(monkeypatch, ["metrics", "shopapp-redis"], scrape=scrape).output
    assert "barely helping" in out


def test_metrics_calls_out_evictions(monkeypatch):
    scrape = dict(FULL_SCRAPE, redis_evicted_keys={"": 512.0})
    out = _run(monkeypatch, ["metrics", "shopapp-redis"], scrape=scrape).output
    assert "over its limit" in out


def test_metrics_calls_out_rejected_connections(monkeypatch):
    scrape = dict(FULL_SCRAPE, redis_rejected_connections={"": 3.0})
    out = _run(monkeypatch, ["metrics", "shopapp-redis"], scrape=scrape).output
    assert "client limit was hit" in out


def test_missing_metrics_are_shown_as_unknown_not_invented(monkeypatch):
    """The core contract: no maxmemory means no percentage, not a made-up one."""
    out = _run(monkeypatch, ["metrics", "shopapp-redis"],
               scrape={"redis_used_memory": {"": 1024.0}}).output
    assert "no maxmemory set" in out
    assert "%" not in out.split("Clients")[0].split("Memory")[1]


def test_metrics_survives_a_node_publishing_nothing(monkeypatch):
    result = _run(monkeypatch, ["metrics", "shopapp-redis"], scrape={})
    assert result.exit_code == 0
    assert "?" in result.output


def test_metrics_accepts_the_renamed_field_variants(monkeypatch):
    """Field names have moved across telegraf versions; both spellings must work."""
    scrape = {"redis_memory_used_bytes": {"": 512.0}, "redis_memory_max_bytes": {"": 1024.0}}
    out = _run(monkeypatch, ["metrics", "shopapp-redis"], scrape=scrape).output
    assert "50.0%" in out


def test_metrics_json_is_machine_readable(monkeypatch):
    result = _run(monkeypatch, ["metrics", "shopapp-redis", "--json"], scrape=FULL_SCRAPE)
    payload = json.loads(result.output)
    assert payload["cluster"] == "shopapp-redis"
    assert payload["memory_percent"] == pytest.approx(78.125)
    assert payload["hit_rate_percent"] == pytest.approx(90.0)
    assert payload["node_cpu_percent"] == pytest.approx(5.0)


def test_hit_rate_given_as_a_ratio_is_scaled_to_a_percentage(monkeypatch):
    scrape = {"redis_keyspace_hitrate": {"": 0.87}}
    result = _run(monkeypatch, ["metrics", "shopapp-redis", "--json"], scrape=scrape)
    assert json.loads(result.output)["hit_rate_percent"] == pytest.approx(87.0)


# ── raw ─────────────────────────────────────────────────────────────────────────
def test_raw_dumps_everything(monkeypatch):
    out = _run(monkeypatch, ["raw", "shopapp-redis"], scrape=FULL_SCRAPE).output
    assert "redis_used_memory" in out and "cpu_usage_idle" in out


def test_raw_grep_filters_by_substring(monkeypatch):
    out = _run(monkeypatch, ["raw", "shopapp-redis", "--grep", "memory"], scrape=FULL_SCRAPE).output
    assert "redis_used_memory" in out
    assert "redis_clients" not in out


def test_raw_grep_accepts_a_glob(monkeypatch):
    out = _run(monkeypatch, ["raw", "shopapp-redis", "--grep", "redis_key*"],
               scrape=FULL_SCRAPE).output
    assert "redis_keyspace_hits" in out
    assert "redis_used_memory" not in out


def test_raw_says_so_when_nothing_matched(monkeypatch):
    out = _run(monkeypatch, ["raw", "shopapp-redis", "--grep", "zzz"], scrape=FULL_SCRAPE).output
    assert "No metrics matched" in out


# ── small helpers ───────────────────────────────────────────────────────────────
def test_first_prefers_the_earlier_name():
    assert _first({"b": {"": 2.0}, "a": {"": 1.0}}, ("a", "b")) == 1.0


def test_first_falls_through_to_the_variant():
    assert _first({"b": {"": 2.0}}, ("a", "b")) == 2.0


def test_first_is_none_when_absent():
    assert _first({}, ("a", "b")) is None


@pytest.mark.parametrize("value,expected", [
    (None, "?"), (512, "512 B"), (2048, "2.0 KB"), (5 * 1024 ** 3, "5.0 GB"),
])
def test_human_bytes(value, expected):
    assert _human_bytes(value) == expected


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
    monkeypatch.setattr(redis_cmd.requests, "get", fake_get)
    assert redis_cmd._scrape_dbaas_prometheus(C(), "db.example.com") == {"pg_up": {'a="b"': 1.0}}
    assert seen["verify"] not in (False, True)          # a CA file, never "skip"
    import os as _os
    assert not _os.path.exists(seen["verify"])          # temp CA removed afterwards
