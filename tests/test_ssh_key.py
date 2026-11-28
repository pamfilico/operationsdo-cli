"""Tests for SSH private-key loading + dry-run connection behavior."""

import base64
import io

import click
import paramiko
import pytest

from operations.ssh import load_private_key, SSHConnection


def _rsa_pem():
    key = paramiko.RSAKey.generate(2048)
    buf = io.StringIO()
    key.write_private_key(buf)
    return key, buf.getvalue()


def test_load_key_from_b64():
    key, pem = _rsa_pem()
    cfg = {"DROPLET_SSH_KEY_B64": base64.b64encode(pem.encode()).decode()}
    loaded = load_private_key(cfg)
    assert loaded is not None
    assert loaded.get_base64() == key.get_base64()  # same public half → same key


def test_load_key_from_path(tmp_path):
    key, pem = _rsa_pem()
    p = tmp_path / "id.pem"
    p.write_text(pem)
    loaded = load_private_key({"DROPLET_SSH_KEY_PATH": str(p)})
    assert loaded is not None
    assert loaded.get_base64() == key.get_base64()


def test_b64_preferred_over_path(tmp_path):
    k_b64, pem_b64 = _rsa_pem()
    k_path, pem_path = _rsa_pem()
    p = tmp_path / "id.pem"
    p.write_text(pem_path)
    cfg = {
        "DROPLET_SSH_KEY_B64": base64.b64encode(pem_b64.encode()).decode(),
        "DROPLET_SSH_KEY_PATH": str(p),
    }
    assert load_private_key(cfg).get_base64() == k_b64.get_base64()


def test_no_key_returns_none():
    assert load_private_key({}) is None
    assert load_private_key({"DROPLET_SSH_KEY_PATH": "/does/not/exist.pem"}) is None


def test_bad_b64_content_raises():
    # valid base64 but the decoded bytes aren't utf-8 text
    bad = base64.b64encode(b"\xff\xfe\xfd\xfc").decode()
    with pytest.raises(click.ClickException):
        load_private_key({"DROPLET_SSH_KEY_B64": bad})


def test_valid_b64_but_not_a_key_raises():
    not_a_key = base64.b64encode(b"hello, definitely not a private key").decode()
    with pytest.raises(click.ClickException):
        load_private_key({"DROPLET_SSH_KEY_B64": not_a_key})


def test_dry_run_connection_makes_no_network_calls():
    # dry_run must not connect; run() returns a benign (0, "", "") without touching the network.
    with SSHConnection("10.255.255.1", "root", "pw", dry_run=True) as conn:
        code, out, err = conn.run("echo hello")
    assert (code, out, err) == (0, "", "")


def test_setup_key_relative_path_resolves_against_rc_project(tmp_path, monkeypatch):
    """Relative DROPLET_SSH_KEY_PATH must resolve inside the rc's project even when operationsdo runs elsewhere."""
    from pathlib import Path
    from operations.commands.setup_key import _resolve_key_path
    proj = tmp_path / "proj"; (proj / "devops" / "operationsdo" / "keys").mkdir(parents=True)
    rc = proj / "devops" / "operationsdo" / "suite.operationsdorc"; rc.write_text("[production]\n")
    elsewhere = tmp_path / "elsewhere"; elsewhere.mkdir(); monkeypatch.chdir(elsewhere)
    got = _resolve_key_path(Path("devops/operationsdo/keys/suite-prod.pem"), rc)
    assert got == proj / "devops" / "operationsdo" / "keys" / "suite-prod.pem"
    assert _resolve_key_path(Path("/abs/x.pem"), rc) == Path("/abs/x.pem")
