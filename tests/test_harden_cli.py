"""CLI-level tests for `operationsdo droplet harden` and `operationsdo droplet ssh-password` using --dry-run (no real droplet)."""

from click.testing import CliRunner

from operations.cli import cli

RC = """\
[production]
DROPLET_IP=10.255.255.1
DROPLET_USER=root
DROPLET_PASSWORD=pw
DEPLOY_PATH=/opt/app

[security]

[[fail2ban]]
enabled = true
maxretry = 4

[[ufw]]
enabled = true
allow_tcp = 22,80,443

[[secrets]]
enabled = true
mode = 600
"""


def _rc(tmp_path):
    p = tmp_path / "suite.operationsdorc"
    p.write_text(RC)
    return str(p)


def test_harden_dry_run_runs_all_enabled(tmp_path):
    r = CliRunner().invoke(cli, ["-c", _rc(tmp_path), "-t", "production", "--dry-run", "harden"])
    assert r.exit_code == 0, r.output
    assert "fail2ban" in r.output and "ufw" in r.output and "secrets" in r.output
    assert "chmod 600" in r.output and "/opt/app" in r.output  # secrets module used DEPLOY_PATH
    assert "[dry-run]" in r.output                             # never actually connected


def test_harden_single_module_only_runs_that_one(tmp_path):
    r = CliRunner().invoke(
        cli, ["-c", _rc(tmp_path), "-t", "production", "--dry-run", "harden", "fail2ban"]
    )
    assert r.exit_code == 0, r.output
    assert "fail2ban" in r.output
    assert "ufw allow" not in r.output  # ufw module did not run


def test_harden_unknown_module_errors(tmp_path):
    r = CliRunner().invoke(cli, ["-c", _rc(tmp_path), "-t", "production", "harden", "bogus"])
    assert r.exit_code != 0
    assert "Unknown module" in r.output


def test_ssh_password_off_dry_run_previews_command(tmp_path):
    r = CliRunner().invoke(
        cli, ["-c", _rc(tmp_path), "-t", "production", "--dry-run", "ssh-password", "off"]
    )
    assert r.exit_code == 0, r.output
    assert "PasswordAuthentication no" in r.output


def test_ssh_password_on_dry_run_previews_command(tmp_path):
    r = CliRunner().invoke(
        cli, ["-c", _rc(tmp_path), "-t", "production", "--dry-run", "ssh-password", "on"]
    )
    assert r.exit_code == 0, r.output
    assert "PasswordAuthentication yes" in r.output


def test_ssh_password_rejects_bad_state(tmp_path):
    r = CliRunner().invoke(cli, ["-c", _rc(tmp_path), "-t", "production", "ssh-password", "maybe"])
    assert r.exit_code != 0
