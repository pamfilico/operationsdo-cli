"""Tests for the [security] / [[module]] parsing used by `operationsdo droplet harden`."""

from pathlib import Path

from operations.commands.harden import parse_security, _truthy, HANDLERS
from operations.config import load_config

SAMPLE_RC = """\
[DEFAULT]
ROOT_DOMAIN=example.com

[production]
DROPLET_IP=1.2.3.4
DROPLET_USER=root
DROPLET_PASSWORD=secret
DEPLOY_PATH=/opt/app

[security]

[[fail2ban]]
enabled = true
maxretry = 5
ignoreip = 1.1.1.1 2.2.2.2

[[ufw]]
enabled = false
allow_tcp = 22,443

[[secrets]]
mode = "600"

[other]
foo = bar
"""


def _write(tmp_path):
    p = tmp_path / "suite.operationsdorc"
    p.write_text(SAMPLE_RC)
    return p


def test_parse_security_returns_all_modules(tmp_path):
    sec = parse_security(_write(tmp_path))
    assert set(sec) == {"fail2ban", "ufw", "secrets"}


def test_parse_security_values_and_quote_stripping(tmp_path):
    sec = parse_security(_write(tmp_path))
    assert sec["fail2ban"]["maxretry"] == "5"
    assert sec["fail2ban"]["ignoreip"] == "1.1.1.1 2.2.2.2"
    assert sec["ufw"]["allow_tcp"] == "22,443"
    assert sec["secrets"]["mode"] == "600"  # surrounding quotes stripped


def test_parse_security_stops_at_next_top_level_section(tmp_path):
    # keys under [other] must NOT bleed into any module
    sec = parse_security(_write(tmp_path))
    assert "other" not in sec
    assert all("foo" not in mod for mod in sec.values())


def test_parse_security_absent_returns_empty(tmp_path):
    p = tmp_path / "rc"
    p.write_text("[production]\nDROPLET_IP=1.2.3.4\n")
    assert parse_security(p) == {}


def test_truthy():
    for v in ("1", "true", "TRUE", "yes", "on", "enabled"):
        assert _truthy(v) is True
    for v in ("0", "false", "no", "off"):
        assert _truthy(v) is False
    assert _truthy(None) is True          # default True
    assert _truthy(None, default=False) is False


def test_handlers_registered():
    assert set(HANDLERS) == {"fail2ban", "ufw", "secrets", "swap", "docker", "ssh", "updates"}


def test_load_config_ignores_security_section(tmp_path):
    # regression: the [security]/[[module]] blocks must NOT leak into the production config,
    # or the deploy would pick up bogus keys.
    cfg = load_config(_write(tmp_path), "production")
    assert cfg["DROPLET_IP"] == "1.2.3.4"
    for leaked in ("MAXRETRY", "ALLOW_TCP", "MODE", "IGNOREIP", "FOO"):
        assert leaked not in cfg
