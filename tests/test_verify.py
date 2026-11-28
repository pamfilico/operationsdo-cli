"""Tests for `operationsdo droplet verify` — the reusable post-deploy health check."""

from click.testing import CliRunner

from operations.cli import cli
from operations.commands.verify import (
    check_ssh,
    check_containers,
    check_nonroot,
    check_http,
    CHECKS,
)

REG = "registry.gitlab.com/pamfilico/adsapp-suite/adsapp_monorepo"

RC = """\
[production]
DROPLET_IP=10.255.255.1
DROPLET_USER=root
DROPLET_PASSWORD=pw
DEPLOY_PATH=/opt/app
HEALTHCHECK_URLS=https://example.com,https://example.com/health

[security]

[[fail2ban]]
enabled = true

[[ufw]]
enabled = true
"""


def _rc(tmp_path):
    p = tmp_path / "suite.operationsdorc"
    p.write_text(RC)
    return str(p)


class FakeConn:
    """Stub SSH connection: maps a command substring -> (rc, stdout, stderr)."""

    def __init__(self, responses):
        self.responses = responses

    def run(self, cmd, stream=True):
        for key, val in self.responses.items():
            if key in cmd:
                return val
        return (0, "", "")


# ── unit tests for individual checks (offline, no droplet) ──
def test_containers_all_healthy():
    conn = FakeConn({"docker ps": (0, "web|Up 2 minutes (healthy)\nworker|Up 3 minutes\n", "")})
    r = check_containers({}, conn, None)
    assert r.passed and "2 up" in r.name


def test_containers_unhealthy_fails():
    conn = FakeConn({"docker ps": (0, "web|Up (unhealthy)\nworker|Up\n", "")})
    r = check_containers({}, conn, None)
    assert not r.passed and "web" in r.message


def test_containers_restarting_fails():
    conn = FakeConn({"docker ps": (0, "web|Restarting (1) 5s ago\n", "")})
    r = check_containers({}, conn, None)
    assert not r.passed and "web" in r.message


def test_containers_none_running_fails():
    conn = FakeConn({"docker ps": (0, "", "")})
    r = check_containers({}, conn, None)
    assert not r.passed


def test_ssh_reachable_ok():
    conn = FakeConn({"echo ok": (0, "ok\n", "")})
    r = check_ssh({"DROPLET_IP": "1.2.3.4"}, conn, None)
    assert r.passed


def test_http_skips_when_unset():
    assert check_http({}, FakeConn({}), None).skipped


def _inspect_out(rows):
    # rows: list of (name, user, image) -> the shell command's name|user|image lines
    return (0, "\n".join(f"{n}|{u}|{i}" for n, u, i in rows) + "\n", "")


def test_nonroot_all_ok_skips_thirdparty():
    conn = FakeConn({"docker ps": _inspect_out([
        ("adsapp_backend", "appuser", f"{REG}/backend:latest"),
        ("adsapp_frontend", "node", f"{REG}/frontend:latest"),
        ("adsapp_redis", "", "redis:7.2-alpine"),          # third-party root → skipped
        ("adsapp_caddy", "", "caddy:2-alpine"),            # third-party root → skipped
    ])})
    r = check_nonroot({}, conn, None)
    assert r.passed and "2 checked" in r.name


def test_nonroot_flags_first_party_root():
    conn = FakeConn({"docker ps": _inspect_out([
        ("adsapp_backend", "", f"{REG}/backend:latest"),   # ours, root → FAIL
    ])})
    r = check_nonroot({}, conn, None)
    assert not r.passed and "adsapp_backend" in r.message


def test_nonroot_honors_exceptions():
    conn = FakeConn({"docker ps": _inspect_out([
        ("crawlerapp_api", "", f"{REG}/crawlerapp-api:latest"),  # ours + root but excepted
    ])})
    r = check_nonroot({"NONROOT_EXCEPTIONS": "crawlerapp_api"}, conn, None)
    assert r.skipped or r.passed  # excepted -> not counted as a failure


def test_checks_registry():
    assert set(CHECKS) == {"ssh", "containers", "nonroot", "http", "security",
                           "ports", "malware", "nextjs", "smtp"}


# ── CLI dry-run tests (no droplet, no network) ──
def test_verify_dry_run_runs_all(tmp_path):
    r = CliRunner().invoke(cli, ["-c", _rc(tmp_path), "-t", "production", "--dry-run", "verify"])
    assert r.exit_code == 0, r.output
    for label in ("SSH reachable", "Containers healthy", "Containers non-root",
                  "HTTP endpoints", "Security baseline"):
        assert label in r.output
    assert "All health checks passed" in r.output


def test_verify_single_check(tmp_path):
    r = CliRunner().invoke(cli, ["-c", _rc(tmp_path), "-t", "production", "--dry-run", "verify", "ssh"])
    assert r.exit_code == 0, r.output
    assert "SSH reachable" in r.output
    assert "Containers healthy" not in r.output


def test_verify_unknown_check_errors(tmp_path):
    r = CliRunner().invoke(cli, ["-c", _rc(tmp_path), "-t", "production", "verify", "bogus"])
    assert r.exit_code != 0
    assert "Unknown check" in r.output


# ── check_http failure classification ────────────────────────────────────────────────────────
import socket

import requests

from operations.commands.verify import _describe_http_failure, _dns_pinned, _is_dns_failure


def _dns_error():
    """A requests ConnectionError shaped like a real name-resolution failure."""
    err = requests.exceptions.ConnectionError("nodename nor servname provided")
    err.__cause__ = socket.gaierror(8, "nodename nor servname provided, or not known")
    return err


def test_is_dns_failure_detects_gaierror_cause():
    assert _is_dns_failure(_dns_error())


def test_is_dns_failure_ignores_refused_connection():
    assert not _is_dns_failure(requests.exceptions.ConnectionError("Connection refused"))


def test_non_dns_failure_keeps_exception_name():
    msg = _describe_http_failure(
        "https://x.test/health", requests.exceptions.ReadTimeout("slow"), "1.2.3.4"
    )
    assert msg == "https://x.test/health [ReadTimeout]"


def test_dns_failure_without_droplet_ip_says_so():
    msg = _describe_http_failure("https://x.test/health", _dns_error(), "")
    assert "does not resolve" in msg and "x.test" in msg


def test_dns_failure_reports_when_droplet_still_serves_it(monkeypatch):
    class _Resp:
        status_code = 200

    monkeypatch.setattr(requests, "get", lambda *a, **k: _Resp())
    msg = _describe_http_failure("https://x.test/health", _dns_error(), "1.2.3.4")
    assert "droplet serves it fine" in msg
    assert "registrar" in msg


def test_dns_failure_reports_when_droplet_also_fails(monkeypatch):
    def _boom(*a, **k):
        raise requests.exceptions.ConnectionError("refused")

    monkeypatch.setattr(requests, "get", _boom)
    msg = _describe_http_failure("https://x.test/health", _dns_error(), "1.2.3.4")
    assert "does not serve it either" in msg


def test_dns_pinned_restores_getaddrinfo():
    original = socket.getaddrinfo
    with _dns_pinned("x.test", "1.2.3.4"):
        assert socket.getaddrinfo is not original
    assert socket.getaddrinfo is original


# ── pubsub worker scaling ─────────────────────────────────────────────────────
from operations.compose_helpers import pubsub_worker_scale_flag


def test_scale_defaults_to_pubsub_worker():
    assert pubsub_worker_scale_flag({}) == " --scale pubsub-worker=1"


def test_scale_honours_count():
    assert pubsub_worker_scale_flag({"PUBSUB_WORKER_COUNT": "3"}) == " --scale pubsub-worker=3"


def test_scale_targets_named_services():
    out = pubsub_worker_scale_flag({"PUBSUB_WORKER_SERVICE": "budgetapp-worker invoiceapp-worker"})
    assert out == " --scale budgetapp-worker=1 --scale invoiceapp-worker=1"


def test_scale_accepts_a_comma_list():
    out = pubsub_worker_scale_flag(
        {"PUBSUB_WORKER_SERVICE": "a-worker,b-worker", "PUBSUB_WORKER_COUNT": "2"}
    )
    assert out == " --scale a-worker=2 --scale b-worker=2"


def test_empty_service_list_disables_scaling():
    assert pubsub_worker_scale_flag({"PUBSUB_WORKER_SERVICE": ""}) == ""


def test_non_numeric_count_still_disables():
    assert pubsub_worker_scale_flag({"PUBSUB_WORKER_COUNT": "zero"}) == ""


def test_malware_message_survives_a_host_finding_without_container():
    """A host-level finding has no 'container' key; formatting must not KeyError."""
    import operations.commands.verify as v

    class _Conn: pass
    monkey = {"procs": [], "conns": [], "host": [{"kind": "cron", "reason": "stray cron"}]}
    orig_collect, orig_analyze = v._scan.collect, v._scan.analyze
    v._scan.collect = lambda *a, **k: {}
    v._scan.analyze = lambda *a, **k: monkey
    try:
        r = v.check_malware({}, _Conn(), None)
    finally:
        v._scan.collect, v._scan.analyze = orig_collect, orig_analyze
    assert not r.passed
    assert "host" in r.message and "stray cron" in r.message


import pytest


# ── rollout: a failed FIRST release must not leave the stack dark ──────────────
def test_failed_first_rollout_starts_containers_and_reports_honestly(monkeypatch):
    """No last-known-good means no rollback target — but `up --wait` failing leaves
    every container in Created. operationsdo must try to start them, not just walk away."""
    import click
    import operations.commands.rollout as r

    calls = []

    class _SSH:
        def run(self, cmd, **kw):
            calls.append(cmd)
            return 0, "", ""

    monkeypatch.setattr(r, "read_last_good", lambda *a, **k: None)
    monkeypatch.setattr(r, "compose_up_wait", lambda *a, **k: 1)          # health gate fails
    monkeypatch.setattr(r, "compose_up_no_wait", lambda *a, **k: (calls.append("up-no-wait"), 0)[1])
    monkeypatch.setattr(r, "failing_health_urls", lambda cfg: [])          # recovers after plain up

    cfg = {"DEPLOY_PATH": "/opt/app", "ENV_FILE": ".env", "COMPOSE_FILE_REGISTRY": "c.yml",
           "ROLLOUT_START_ON_FAILURE": "1"}
    with pytest.raises(click.ClickException) as exc:
        r.run(_SSH(), cfg, tag="sha123", registry=True)

    assert "up-no-wait" in calls, "operationsdo walked away without starting the containers"
    assert "site is up" in str(exc.value)
    assert "UNVERIFIED" in str(exc.value)


def test_failed_first_rollout_says_still_down_when_it_cannot_recover(monkeypatch):
    import click
    import operations.commands.rollout as r

    class _SSH:
        def run(self, cmd, **kw):
            return 0, "", ""

    monkeypatch.setattr(r, "read_last_good", lambda *a, **k: None)
    monkeypatch.setattr(r, "compose_up_wait", lambda *a, **k: 1)
    monkeypatch.setattr(r, "compose_up_no_wait", lambda *a, **k: 0)
    monkeypatch.setattr(r, "failing_health_urls", lambda cfg: ["https://x/health"])

    cfg = {"DEPLOY_PATH": "/opt/app", "ENV_FILE": ".env", "COMPOSE_FILE_REGISTRY": "c.yml",
           "ROLLOUT_START_ON_FAILURE": "1"}
    with pytest.raises(click.ClickException) as exc:
        r.run(_SSH(), cfg, tag="sha123", registry=True)
    assert "STILL DOWN" in str(exc.value)
