"""`operationsdo gitlab runner` — the runner commands live under the gitlab group, and the old
top-level spelling still works but says so.

The work (SSH, GitLab API) is in ``operations.commands.runner`` and has its own tests; these
pin the click wiring only.
"""

from __future__ import annotations

import pytest

from sdk_http import FakeApiSdk
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import gitlab_runner, runner

RC = """[DEFAULT]
DROPLET_IP=203.0.113.9
DROPLET_USER=root
DROPLET_PASSWORD=pw
OPERATIONS_API_KEY=ops_test
OPERATIONS_CLIENT_ID=widgets
OPERATIONS_API_URL=http://localhost:7010

[production]
"""

COMMANDS = {"status", "install", "register", "use", "remove", "configure", "reclaim", "cache",
            "setup", "machines", "spawn", "settings", "apply", "resize", "sizes", "rm-machine",
            "list", "pause", "resume", "rm", "attach", "inspect", "clean", "rename", "jobs-of",
            "activity"}


@pytest.fixture
def rc(tmp_path):
    path = tmp_path / ".operationsdorc"
    path.write_text(RC)
    return str(path)


def test_runner_is_a_subgroup_of_gitlab():
    result = CliRunner().invoke(cli, ["gitlab", "runner", "--help"])
    assert result.exit_code == 0
    listed = {line.split()[0] for line in result.output.splitlines()
              if line.startswith("  ") and line.strip() and not line.startswith("   ")}
    assert COMMANDS <= listed


def test_gitlab_help_lists_runner():
    result = CliRunner().invoke(cli, ["gitlab", "--help"])
    assert result.exit_code == 0
    assert "runner" in result.output


def test_use_reaches_the_runner_module_through_the_new_path(rc, monkeypatch):
    seen = {}

    def fake_use(config, mode, runner_cfg=None, dry_run=False):
        seen.update(mode=mode, client=config["OPERATIONS_CLIENT_ID"], dry_run=dry_run)

    monkeypatch.setattr(runner, "use", fake_use)
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "runner", "use", "local"],
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert seen == {"mode": "local", "client": "widgets", "dry_run": False}


def test_old_top_level_spelling_still_works_and_warns(rc, monkeypatch):
    seen = {}
    monkeypatch.setattr(runner, "use",
                        lambda config, mode, runner_cfg=None, dry_run=False: seen.update(mode=mode))
    result = CliRunner().invoke(cli, ["-c", rc, "runner", "use", "cloud"],
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert seen == {"mode": "cloud"}
    assert "operationsdo gitlab runner" in result.output


def test_old_spelling_is_hidden_from_the_top_level_help():
    result = CliRunner().invoke(cli, ["--help"])
    assert result.exit_code == 0
    assert "\n  runner" not in result.output


def test_alias_carries_every_command():
    assert set(gitlab_runner.runner_alias.commands) == set(gitlab_runner.runner_group.commands)


class _FakeApi(FakeApiSdk):
    def __init__(self):
        self.calls = []

    def _m(self, **over):
        m = {"id": "m-1", "name": "ci-box", "status": "spawning", "gitlab_runner_id": None,
             "size_slug": "s-2vcpu-4gb", "region_slug": "fra1", "ip_address": None,
             "last_error": None, "settings": {"concurrent": 1}}
        m.update(over)
        return m

    def get(self, path, **kw):
        self.calls.append(("GET", path, None))
        if path.endswith("/runners"):
            return {"runners": [{"id": 7, "machine": self._m(status="ready", gitlab_runner_id=7)}],
                    "machines": [self._m(id="m-2", name="spare")]}
        if path.endswith("/catalogue"):
            return {"sizes": [{"slug": "s-1vcpu-1gb", "vcpus": 1, "memory": 1024, "price_monthly": 6}],
                    "regions": [{"slug": "fra1"}], "defaults": {"size": "s-1vcpu-1gb", "region": "fra1"}}
        return self._m()

    def post(self, path, body=None, **kw):
        self.calls.append(("POST", path, body))
        if path.endswith("/runners/attach"):
            return {"attached": True, "name": "box-group-b", "runner_id": 9,
                    "runner_type": "group_type"}
        if path.endswith("/configure"):
            return self._m(status="ready", summary="configured 1 runner block(s)")
        return self._m(status="resizing" if path.endswith("/resize") else "spawning")

    def put(self, path, body=None, **kw):
        self.calls.append(("PUT", path, body))
        return self._m(settings=body)

    def delete(self, path, **kw):
        self.calls.append(("DELETE", path, None))
        return {"deleted": True, "droplet_deleted": path.endswith("droplet=1")}


@pytest.fixture
def ops_api(monkeypatch):
    fake = _FakeApi()
    monkeypatch.setattr(gitlab_runner, "api_for", lambda config, **kw: fake)
    return fake


def _run(rc, *args):
    return CliRunner().invoke(cli, ["-c", rc, "gitlab", "runner", *args], catch_exceptions=False)


def test_spawn_posts_a_machine_for_the_rc_client(rc, ops_api):
    result = _run(rc, "spawn", "ci-box", "--size", "s-2vcpu-4gb", "--concurrent", "2", "--tag", "fast")
    assert result.exit_code == 0, result.output
    method, path, body = ops_api.calls[0]
    assert (method, path) == ("POST", "/gitlab/clients/widgets/runner-machines")
    assert body == {"name": "ci-box", "scope": "project", "size": "s-2vcpu-4gb",
                    "settings": {"concurrent": 2, "docker_socket": True, "tags": ["fast"]}}
    assert "Spawning" in result.output


def test_machines_lists_registered_and_unregistered_ones(rc, ops_api):
    result = _run(rc, "machines")
    assert result.exit_code == 0, result.output
    assert "ci-box" in result.output and "spare" in result.output and "runner=7" in result.output


def test_settings_set_then_apply(rc, ops_api):
    result = _run(rc, "settings", "m-1", "concurrent=3", "docker_socket=false", "--apply")
    assert result.exit_code == 0, result.output
    assert ("PUT", "/gitlab/clients/widgets/runner-machines/m-1/settings",
            {"concurrent": "3", "docker_socket": "false"}) in ops_api.calls
    assert any(c[0] == "POST" and c[1].endswith("/runner-machines/m-1/configure") for c in ops_api.calls)
    assert "Applied: configured 1 runner block(s)" in result.output


def test_resize_and_rm_machine(rc, ops_api):
    assert _run(rc, "resize", "m-1", "s-1vcpu-1gb").exit_code == 0
    assert ("POST", "/gitlab/clients/widgets/runner-machines/m-1/resize", {"size": "s-1vcpu-1gb"}) in ops_api.calls
    result = _run(rc, "rm-machine", "m-1", "--droplet", "--yes")
    assert result.exit_code == 0, result.output
    assert ("DELETE", "/gitlab/clients/widgets/runner-machines/m-1?droplet=1", None) in ops_api.calls
    assert "and its droplet" in result.output


def test_sizes_reads_the_catalogue(rc, ops_api):
    result = _run(rc, "sizes")
    assert result.exit_code == 0 and "s-1vcpu-1gb" in result.output and "fra1" in result.output


def test_list_shows_runner_records_with_their_machine(rc, ops_api):
    result = _run(rc, "list")
    assert result.exit_code == 0, result.output
    assert result.output.startswith("7 ") and "machine=m-1" in result.output


def test_pause_resume_and_rm_a_runner_record(rc, ops_api):
    assert _run(rc, "pause", "7").exit_code == 0
    assert _run(rc, "resume", "7").exit_code == 0
    result = _run(rc, "rm", "7", "--yes")
    assert result.exit_code == 0, result.output
    assert ("POST", "/gitlab/clients/widgets/runners/7/pause", None) in ops_api.calls
    assert ("POST", "/gitlab/clients/widgets/runners/7/resume", None) in ops_api.calls
    assert ("DELETE", "/gitlab/clients/widgets/runners/7", None) in ops_api.calls
    assert "Deleted runner 7" in result.output


def test_a_machine_id_pauses_resumes_cleans_and_inspects_the_whole_machine(rc, ops_api):
    base = "/gitlab/clients/widgets/runner-machines/m-1"
    for args, method, path in ((("pause", "m-1"), "POST", "pause"), (("resume", "m-1"), "POST", "resume"),
                               (("clean", "m-1"), "POST", "prune"), (("inspect", "m-1"), "GET", "inspect")):
        result = _run(rc, *args)
        assert result.exit_code == 0, result.output
        assert (method, f"{base}/{path}", None) in ops_api.calls


def test_attach_registers_a_machine_for_the_rc_clients_group(rc, ops_api):
    result = _run(rc, "attach", "m-1", "--group", "group-b")
    assert result.exit_code == 0, result.output
    assert ("POST", "/gitlab/clients/widgets/runners/attach",
            {"machine_id": "m-1", "scope": "group", "group": "group-b"}) in ops_api.calls
    assert "Registered box-group-b" in result.output and "runner 9" in result.output
