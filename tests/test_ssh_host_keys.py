"""SSH host keys: accepted the first time, a CHANGED key refused (ssh's accept-new)."""

from __future__ import annotations

import paramiko
import pytest

from operations.ssh import known_hosts_path, trust_on_first_use

@pytest.fixture
def kh(tmp_path, monkeypatch):
    path = tmp_path / "known_hosts"
    monkeypatch.setenv("OPERATIONSDO_KNOWN_HOSTS", str(path))
    return path

def test_path_honours_the_override(kh):
    assert known_hosts_path() == kh

def test_first_use_records_the_key_and_a_change_is_refused(kh):
    key_a = paramiko.RSAKey.generate(1024)
    key_b = paramiko.RSAKey.generate(1024)

    first = paramiko.SSHClient()
    trust_on_first_use(first)
    assert kh.exists() and oct(kh.stat().st_mode & 0o777) == "0o600"
    first._log = lambda *a: None                                     # no live transport in a unit test
    first._policy.missing_host_key(first, "203.0.113.7", key_a)     # what connect() calls on a new host
    assert "203.0.113.7" in kh.read_text()

    later = paramiko.SSHClient()
    trust_on_first_use(later)
    known = later.get_host_keys().lookup("203.0.113.7")
    assert known is not None and known[key_a.get_name()] == key_a  # same key → accepted by connect()
    assert known[key_b.get_name()] != key_b                       # different key → BadHostKeyException
