"""`operationsdo update` + the once-a-day notice. git and pipx are faked; nothing reaches GitHub."""

import json
import subprocess
import time

import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import update

LS_REMOTE = (
    "aaa\trefs/tags/v0.9.0\n"
    "bbb\trefs/tags/v0.45.1\n"
    "ccc\trefs/tags/v0.46.0\n"
    "ddd\trefs/tags/v0.46.0-rc1\n"
    "eee\trefs/tags/not-a-version\n"
)


@pytest.fixture
def git_lists_tags(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[:2] == ["git", "ls-remote"]:
            return subprocess.CompletedProcess(command, 0, stdout=LS_REMOTE, stderr="")
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
    monkeypatch.setattr(update.subprocess, "run", run)
    monkeypatch.setattr(update.shutil, "which", lambda name: f"/usr/bin/{name}")
    return calls


@pytest.fixture(autouse=True)
def isolated_cache(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("OPERATIONSDO_NO_UPDATE_CHECK", "1")
    monkeypatch.chdir(tmp_path)


def test_latest_release_is_the_highest_numeric_tag(git_lists_tags):
    assert update.latest_release() == "v0.46.0"   # numeric, not string order; rc and junk tags ignored
    assert git_lists_tags[0][-2:] == ["https://github.com/pamfilico/operationsdo-cli.git", "v*"]


def test_latest_release_without_git_is_none(monkeypatch):
    monkeypatch.setattr(update.shutil, "which", lambda name: None)
    assert update.latest_release() is None


@pytest.mark.parametrize("candidate, current, newer", [
    ("v0.46.0", "0.45.1", True), ("v0.45.1", "0.45.1", False), ("v0.9.0", "0.45.1", False),
    (None, "0.45.1", False), ("v0.46.0", None, False),
])
def test_is_newer(candidate, current, newer):
    assert update.is_newer(candidate, current) is newer


def test_check_only_reports_without_installing(git_lists_tags, monkeypatch):
    monkeypatch.setattr(update, "installed_version", lambda: "0.45.1")
    result = CliRunner().invoke(cli, ["update", "--check"])
    assert result.exit_code == 0, result.output
    assert "installed: 0.45.1   latest: v0.46.0" in result.output
    assert "Update available" in result.output
    assert not any(command[0] == "pipx" for command in git_lists_tags)


def test_up_to_date_does_nothing(git_lists_tags, monkeypatch):
    monkeypatch.setattr(update, "installed_version", lambda: "0.46.0")
    result = CliRunner().invoke(cli, ["update"])
    assert "up to date" in result.output
    assert not any(command[0] == "pipx" for command in git_lists_tags)


def test_update_runs_pipx_for_the_latest_tag(git_lists_tags, monkeypatch):
    monkeypatch.setattr(update, "installed_version", lambda: "0.45.1")
    monkeypatch.setattr(update, "installed_with_pipx", lambda: True)
    result = CliRunner().invoke(cli, ["update"])
    assert result.exit_code == 0, result.output
    assert git_lists_tags[-1] == ["pipx", "install", "--force",
                                  "git+https://github.com/pamfilico/operationsdo-cli.git@v0.46.0"]
    assert "now v0.46.0" in result.output


def test_requested_version_installs_that_tag_even_if_older(git_lists_tags, monkeypatch):
    monkeypatch.setattr(update, "installed_version", lambda: "0.46.0")
    monkeypatch.setattr(update, "installed_with_pipx", lambda: True)
    result = CliRunner().invoke(cli, ["update", "--version", "0.45.1"])
    assert result.exit_code == 0, result.output
    assert git_lists_tags[-1][-1].endswith("@v0.45.1")


def test_not_a_pipx_install_explains_instead_of_installing(git_lists_tags, monkeypatch):
    monkeypatch.setattr(update, "installed_version", lambda: "0.45.1")
    monkeypatch.setattr(update, "installed_with_pipx", lambda: False)
    result = CliRunner().invoke(cli, ["update"])
    assert result.exit_code == 1
    assert "not installed with pipx" in result.output
    assert not any(command[0] == "pipx" for command in git_lists_tags)


def test_bad_version_is_a_usage_error():
    assert CliRunner().invoke(cli, ["update", "--version", "latest"]).exit_code == 2


# ── the once-a-day notice ──────────────────────────────────────────────────────────────────────────

@pytest.fixture
def terminal(monkeypatch):
    monkeypatch.delenv("OPERATIONSDO_NO_UPDATE_CHECK", raising=False)
    monkeypatch.delenv("CI", raising=False)
    monkeypatch.setattr(update, "notices_enabled", lambda: True)
    monkeypatch.setattr(update, "installed_version", lambda: "0.45.1")


def test_notice_checks_once_then_uses_the_cache(terminal, monkeypatch, capsys):
    lookups = []
    monkeypatch.setattr(update, "latest_release", lambda timeout=10: lookups.append(timeout) or "v0.46.0")
    update.maybe_print_update_notice("droplet")
    update.maybe_print_update_notice("droplet")
    assert lookups == [update.NOTICE_TIMEOUT_SECONDS]
    assert capsys.readouterr().err.count("operationsdo v0.46.0 is available (you have 0.45.1)") == 2
    assert json.loads(update._cache_path().read_text())["latest"] == "v0.46.0"


def test_notice_rechecks_after_a_day(terminal, monkeypatch):
    update._cache_path().parent.mkdir(parents=True)
    update._cache_path().write_text(json.dumps({"checked_at": time.time() - 2 * 86400, "latest": "v0.45.1"}))
    monkeypatch.setattr(update, "latest_release", lambda timeout=10: "v0.46.0")
    update.maybe_print_update_notice("stack")
    assert json.loads(update._cache_path().read_text())["latest"] == "v0.46.0"


def test_no_notice_in_ci_or_when_disabled(monkeypatch, capsys):
    monkeypatch.setattr(update, "latest_release", lambda timeout=10: pytest.fail("must not look up"))
    monkeypatch.setenv("CI", "true")
    update.maybe_print_update_notice("stack")
    monkeypatch.delenv("CI")
    monkeypatch.setenv("OPERATIONSDO_NO_UPDATE_CHECK", "1")
    update.maybe_print_update_notice("stack")
    assert capsys.readouterr().err == ""


def test_notice_never_breaks_the_command(terminal, monkeypatch):
    def broken(timeout=10):
        raise RuntimeError("boom")
    monkeypatch.setattr(update, "latest_release", broken)
    update.maybe_print_update_notice("stack")   # does not raise


def test_no_notice_for_update_itself(terminal, monkeypatch, capsys):
    monkeypatch.setattr(update, "latest_release", lambda timeout=10: "v0.46.0")
    update.maybe_print_update_notice("update")
    update.maybe_print_update_notice("doctor")
    assert capsys.readouterr().err == ""
