"""Preflight on a hardened droplet (key-only SSH) with a client-scoped operations.do key (0.56.3).

an app, 2026-12-05: the deploy connected fine with its key, but preflight's SSH probe tried only
DROPLET_PASSWORD (refused: publickey only) and the /sdk/* probes got 403 for the client-scoped key.
Every CI deploy therefore needed --skip-preflight.
"""
from unittest import mock

from operations.commands import preflight


class _Conn:
    def __init__(self, rc=0):
        self.rc = rc

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, cmd, stream=False):
        return self.rc, "ok", ""


BASE = {"DROPLET_IP": "203.0.113.5", "DROPLET_USER": "root"}


def test_ssh_uses_the_deploy_factory_with_key_auth():
    cfg = {**BASE, "DROPLET_SSH_KEY_B64": "eA==", "DROPLET_PASSWORD": "pw"}
    with mock.patch("paramiko.SSHClient") as pw_client:
        r = preflight.check_ssh_connect(cfg, ssh_factory=lambda: _Conn(0))
    assert r.passed and not r.skipped
    pw_client.assert_not_called()  # never the password path when the deploy's factory exists


def test_ssh_factory_failure_is_reported():
    def boom():
        raise RuntimeError("no route")
    r = preflight.check_ssh_connect({**BASE, "DROPLET_SSH_KEY_B64": "eA=="}, ssh_factory=boom)
    assert not r.passed and "no route" in r.message


def test_ssh_key_only_without_factory_is_not_a_failure():
    r = preflight.check_ssh_connect({**BASE, "DROPLET_SSH_KEY_PATH": "/k"})
    assert r.passed and r.skipped


def test_ssh_without_any_credential_fails():
    r = preflight.check_ssh_connect(dict(BASE))
    assert not r.passed


def _resp(code):
    m = mock.Mock()
    m.status_code = code
    m.json.return_value = {"data": {"database": "connected"}}
    return m


API = {"OPERATIONS_API_KEY": "k", "OPERATIONS_API_URL": "https://api.example"}


def test_api_checks_skip_403_for_a_client_scoped_key():
    cfg = {**API, "OPERATIONS_CLIENT_ID": "42"}
    with mock.patch.object(preflight.requests, "get", return_value=_resp(403)):
        h = preflight.check_api_health(cfg)
        d = preflight.check_api_deploy_status(cfg)
    assert h.passed and h.skipped
    assert d.passed and d.skipped


def test_api_checks_still_fail_403_for_an_account_key():
    with mock.patch.object(preflight.requests, "get", return_value=_resp(403)):
        h = preflight.check_api_health(dict(API))
        d = preflight.check_api_deploy_status(dict(API))
    assert not h.passed and not d.passed


def test_api_checks_fail_other_errors_for_a_client_key():
    cfg = {**API, "OPERATIONS_CLIENT_ID": "42"}
    with mock.patch.object(preflight.requests, "get", return_value=_resp(500)):
        assert not preflight.check_api_health(cfg).passed
