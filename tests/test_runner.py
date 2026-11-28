"""Tests for `operationsdo runner` — the self-hosted GitLab runner commands."""

import configparser
import textwrap
from pathlib import Path

import pytest

from sdk_http import FakeApiSdk

from operations.commands import runner as runner_cmd
from operations.config import load_runner


# --------------------------------------------------------------------------- #
# [runner] section parsing
# --------------------------------------------------------------------------- #
def _rc(tmp_path: Path, body: str) -> Path:
    path = tmp_path / ".operationsdorc"
    path.write_text(textwrap.dedent(body))
    return path


def test_load_runner_reads_the_section(tmp_path):
    path = _rc(tmp_path, """
        [production]
        DROPLET_IP = 1.2.3.4

        [runner]
        name = demo-droplet
        concurrent = 4
    """)
    assert load_runner(path) == {"name": "demo-droplet", "concurrent": "4"}


def test_load_runner_absent_section_is_not_an_error(tmp_path):
    path = _rc(tmp_path, """
        [production]
        DROPLET_IP = 1.2.3.4
    """)
    assert load_runner(path) is None


def test_load_runner_ignores_bare_key_value_files(tmp_path):
    """A sectionless rc cannot carry [runner]; it must not blow up."""
    path = _rc(tmp_path, "DROPLET_IP=1.2.3.4\nGITLAB_TOKEN=x\n")
    assert load_runner(path) is None


def test_settings_merge_over_defaults():
    merged = runner_cmd.settings({"concurrent": "8", "image": "docker:24"})
    assert merged["concurrent"] == "8"
    assert merged["image"] == "docker:24"
    # untouched keys keep their default
    assert merged["executor"] == "docker"
    assert merged["url"] == "https://gitlab.com"


def test_blank_values_do_not_override_defaults():
    """A key left empty in the rc means "use the default", not "use empty"."""
    merged = runner_cmd.settings({"image": "   ", "executor": ""})
    assert merged["image"] == "docker:latest"
    assert merged["executor"] == "docker"


# --------------------------------------------------------------------------- #
# operations.do is the only thing the runner commands talk to
# --------------------------------------------------------------------------- #
import click  # noqa: E402

PATH = "/gitlab/clients/proj/runners"


class _FakeOps(FakeApiSdk):
    """operations.do's runners endpoints, as the CLI sees them."""

    def __init__(self, runners, shared=True):
        self.runners = runners
        self.shared = shared
        self.calls = []

    def _state(self):
        return {"binding": {"project_path": "ns/proj", "project_id": 42,
                            "client": {"slug": "proj"}},
                "shared_runners_enabled": self.shared,
                "mode": "cloud" if self.shared else "local",
                "runners": self.runners}

    def get(self, path, **kw):
        self.calls.append(("GET", path, None))
        return self._state()

    def put(self, path, body=None, **kw):
        self.calls.append(("PUT", path, body))
        own = [r for r in self.runners if r["runner_type"] == "project_type"]
        if body["mode"] == "local" and not own:
            raise click.ClickException("operations.do (400): No project runner is registered")
        self.shared = body["mode"] == "cloud"
        for r in own:
            r["paused"] = self.shared
        return self._state()

    def post(self, path, body=None, **kw):
        self.calls.append(("POST", path, body))
        return {"id": 9, "description": body["name"], "token": "glrt-once"}

    def delete(self, path, **kw):
        self.calls.append(("DELETE", path, None))
        return {}


class _FakeSSH:
    def __init__(self):
        self.commands = []

    def run(self, cmd, stream=False):
        self.commands.append(cmd)
        return 0, "", ""


def _cfg():
    return {"OPERATIONS_API_KEY": "ops_x", "OPERATIONS_CLIENT_ID": "proj"}


@pytest.fixture
def ops(monkeypatch):
    fake = _FakeOps([{"id": 7, "description": "demo-droplet", "runner_type": "project_type",
                      "paused": False, "online": True, "tag_list": []},
                     {"id": 2, "description": "saas-linux-small", "runner_type": "instance_type",
                      "paused": False}])
    monkeypatch.setattr(runner_cmd, "api_for", lambda config, **kw: fake)
    return fake


def test_every_call_goes_to_operations_do(ops):
    runner_cmd.use(_cfg(), "local")
    runner_cmd.status(None, _cfg())
    assert ops.calls and all(path.startswith(PATH) for _, path, _ in ops.calls)


def test_own_runners_excludes_shared_runners(ops):
    """The listing holds every runner the project can USE, GitLab's shared fleet
    included. Only project-owned ones may ever be paused, deleted or matched."""
    state = ops.get(PATH)
    own = runner_cmd._own_runners(state, runner_cmd.settings(None))
    assert [r["id"] for r in own] == [7]
    group = runner_cmd._own_runners(state, runner_cmd.settings({"scope": "group", "group": "g"}))
    assert group == []


def test_use_local_is_one_routing_call(ops):
    runner_cmd.use(_cfg(), "local")
    assert ops.calls == [("PUT", f"{PATH}/routing", {"mode": "local"})]
    assert ops.shared is False and ops.runners[0]["paused"] is False


def test_use_cloud_is_one_routing_call(ops):
    runner_cmd.use(_cfg(), "cloud")
    assert ops.calls == [("PUT", f"{PATH}/routing", {"mode": "cloud"})]
    assert ops.shared is True and ops.runners[0]["paused"] is True


def test_use_local_refuses_when_nothing_is_registered(monkeypatch):
    fake = _FakeOps([])
    monkeypatch.setattr(runner_cmd, "api_for", lambda config, **kw: fake)
    with pytest.raises(click.ClickException, match="No project runner"):
        runner_cmd.use(_cfg(), "local")


def test_use_rejects_an_unknown_mode(ops):
    with pytest.raises(click.UsageError):
        runner_cmd.use(_cfg(), "sideways")
    assert ops.calls == []


def test_use_dry_run_changes_nothing(ops):
    runner_cmd.use(_cfg(), "local", dry_run=True)
    assert [c for c in ops.calls if c[0] == "PUT"] == []


def test_register_creates_through_operations_do_then_registers_the_droplet(ops, monkeypatch):
    monkeypatch.setattr(runner_cmd, "configure", lambda *a, **k: None)
    ssh = _FakeSSH()
    runner_cmd.register(ssh, _cfg(), {"name": "ci-box", "docker_socket": "true"})
    post = [c for c in ops.calls if c[0] == "POST"][0]
    assert post[1] == PATH
    assert post[2] == {"name": "ci-box", "scope": "project", "tags": [], "run_untagged": True,
                       "locked": True}
    cmd = ssh.commands[-1]
    assert "gitlab-runner register" in cmd and "--token 'glrt-once'" in cmd
    assert "--docker-volumes /var/run/docker.sock:/var/run/docker.sock" in cmd
    assert "--docker-volumes /builds:/builds" in cmd


def test_register_skips_a_runner_that_already_exists(ops, monkeypatch):
    monkeypatch.setattr(runner_cmd, "_container_running", lambda ssh, name: True)
    runner_cmd.register(_FakeSSH(), _cfg(), {"name": "demo-droplet"})
    assert [c for c in ops.calls if c[0] == "POST"] == []


def test_register_group_scope_names_the_group_not_a_repo(ops, monkeypatch):
    monkeypatch.setattr(runner_cmd, "configure", lambda *a, **k: None)
    runner_cmd.register(_FakeSSH(), _cfg(), {"scope": "group", "group": "pamfilico"})
    post = [c for c in ops.calls if c[0] == "POST"][0][2]
    assert post["scope"] == "group" and post["group"] == "pamfilico"
    assert post["name"] == "pamfilico-group-runner" and "locked" not in post


def test_remove_deletes_only_the_runner_with_this_name(ops):
    ssh = _FakeSSH()
    runner_cmd.remove(ssh, _cfg(), {"name": "demo-droplet"})
    assert ("DELETE", f"{PATH}/7", None) in ops.calls
    assert not any(path.endswith("/2") for _, path, _ in ops.calls)
    assert any("docker rm -f gitlab-runner" in c for c in ssh.commands)


def test_untagged_false_without_tags_is_refused(ops):
    """run_untagged=false plus no tags is a runner that can never match a job."""
    with pytest.raises(click.ClickException, match="run_untagged"):
        runner_cmd.register(None, _cfg(), {"run_untagged": "false", "tags": ""})
    assert ops.calls == []


def test_an_rc_without_an_operations_do_key_is_told_what_to_add():
    with pytest.raises(click.ClickException, match="OPERATIONS_API_KEY"):
        runner_cmd.use({"OPERATIONS_CLIENT_ID": "proj"}, "local")
    with pytest.raises(click.ClickException, match="OPERATIONS_CLIENT_ID"):
        runner_cmd.use({"OPERATIONS_API_KEY": "ops_x"}, "local")


# ── group-scoped runners ────────────────────────────────────────────────────
#
# A runner on an app's own droplet is locked to that project on purpose: a box
# paid for by one app must not quietly run another's pipelines while serving
# its production. A droplet dedicated to CI removes that objection entirely —
# there is no production on it — so one group runner replaces N per-repo
# registrations and repos need no setup at all.


def test_scope_defaults_to_project():
    """Every existing rc keeps its behaviour untouched."""
    from operations.commands.runner import settings

    assert settings(None)["scope"] == "project"
    assert settings({"name": "x"})["scope"] == "project"


def test_a_group_runner_does_not_require_a_repo_url():
    """A CI droplet has no repo of its own to name.

    Demanding GITLAB_REPO_URL would force it to point at an unrelated
    repository purely to satisfy a check.
    """
    from operations.commands.runner import required_keys

    keys = required_keys({"scope": "group", "group": "pamfilico"})
    assert "GITLAB_REPO_URL" not in keys
    assert {"DROPLET_IP", "DROPLET_USER"} <= set(keys)
    # GitLab access is no longer an rc key: GITLAB_TOKEN, or operations.do.
    assert "GITLAB_TOKEN" not in keys


def test_no_scope_needs_a_repo_url_or_a_gitlab_token():
    """The project is the client's binding in operations.do, so the rc names neither."""
    from operations.commands.runner import required_keys

    for cfg in (None, {"scope": "project"}, {"scope": "group", "group": "g"}):
        assert "GITLAB_REPO_URL" not in required_keys(cfg)
        assert "GITLAB_TOKEN" not in required_keys(cfg)
        assert {"DROPLET_IP", "DROPLET_USER"} <= set(required_keys(cfg))


def test_group_scope_without_a_group_is_refused(monkeypatch):
    """Fail with the fix, not with a KeyError from the API layer."""
    import click
    import pytest

    from operations.commands import runner

    with pytest.raises(click.ClickException) as exc:
        runner.register(object(), {"GITLAB_TOKEN": "t"},
                        {"scope": "group"}, dry_run=True)
    assert "requires `group" in str(exc.value)


def test_an_invalid_scope_is_refused():
    import click
    import pytest

    from operations.commands import runner

    with pytest.raises(click.ClickException) as exc:
        runner.register(object(), {"GITLAB_TOKEN": "t"},
                        {"scope": "nonsense"}, dry_run=True)
    assert "'project' or 'group'" in str(exc.value)


def test_a_group_runner_payload_names_the_group_and_is_not_locked(ops, capsys):
    """The wire format, pinned: scope=group + group, and NO `locked` — locked is a
    project-runner concept. operations.do resolves the group id and checks it contains
    the bound project; the CLI never sees a GitLab id."""
    runner_cmd.register(object(), _cfg(), {"scope": "group", "group": "pamfilico"},
                        dry_run=True)
    out = capsys.readouterr().out
    assert '"scope": "group"' in out and '"group": "pamfilico"' in out
    assert "locked" not in out
    assert [c for c in ops.calls if c[0] == "POST"] == []


def test_a_204_with_an_empty_body_does_not_raise():
    """DELETE /runners/:id answers 204 with no body.

    Parsing it unconditionally raised JSONDecodeError *after* the delete had
    already succeeded, so `runner remove` removed the runner and then died with
    a stack trace — leaving the operator unable to tell whether it worked.
    """
    import io
    from unittest.mock import patch

    from operations.commands.ci_vars import _api_request

    class _Resp(io.BytesIO):
        status = 204
        def __enter__(self): return self
        def __exit__(self, *a): return False

    with patch("urllib.request.urlopen", return_value=_Resp(b"")):
        status, body = _api_request("DELETE", "https://x/runners/1", "tok")
    assert status == 204
    assert body == {}


def test_a_non_json_body_is_returned_not_raised():
    """An HTML error page from a proxy must not crash the caller either."""
    import io
    from unittest.mock import patch

    from operations.commands.ci_vars import _api_request

    class _Resp(io.BytesIO):
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    with patch("urllib.request.urlopen", return_value=_Resp(b"<html>502</html>")):
        status, body = _api_request("GET", "https://x", "tok")
    assert status == 200
    assert "502" in body["_raw"]


# ── reclaim ─────────────────────────────────────────────────────────────────


def test_reclaim_refuses_while_the_runner_is_running(monkeypatch):
    """Freeing the cache under a live runner is worse than not freeing it.

    It deletes the layers the next build is about to reuse, and the container
    prune can catch a job container mid-build.
    """
    import click
    import pytest

    from operations.commands import runner

    monkeypatch.setattr(runner, "_container_running", lambda ssh, name: True)
    with pytest.raises(click.ClickException) as exc:
        runner.reclaim(object(), {}, None)
    assert "refusing to reclaim" in str(exc.value).lower()


def test_reclaim_never_touches_volumes_or_running_containers():
    """The safety property, asserted against the script itself.

    A volume is data. This command exists to be safe on live production, so
    `volume prune` must never appear in it — and `docker rm`/`stop` of running
    containers likewise.
    """
    from operations.commands.runner import _RECLAIM_SCRIPT

    assert "volume prune" not in _RECLAIM_SCRIPT
    assert "docker stop" not in _RECLAIM_SCRIPT
    assert "docker rm " not in _RECLAIM_SCRIPT
    # what it SHOULD do
    assert "builder prune" in _RECLAIM_SCRIPT
    assert "image prune" in _RECLAIM_SCRIPT


def test_reclaim_reports_before_and_after():
    """A reclaim that does not show what it freed is untrustworthy."""
    from operations.commands.runner import _RECLAIM_SCRIPT

    assert _RECLAIM_SCRIPT.count("docker system df") == 2
    assert "BEFORE" in _RECLAIM_SCRIPT and "AFTER" in _RECLAIM_SCRIPT


def test_reclaim_dry_run_touches_nothing(monkeypatch, capsys):
    from operations.commands import runner

    calls = []
    class _SSH:
        def run(self, cmd, stream=False):
            calls.append(cmd); return 0, "", ""
    runner.reclaim(_SSH(), {}, None, dry_run=True)
    out = capsys.readouterr().out
    assert "would NOT touch" in out
    assert all("prune" not in c for c in calls), calls


def test_configure_with_the_host_socket_shares_the_builds_dir(monkeypatch):
    """Compose bind mounts in a job are resolved by the host daemon: /builds must be the host's."""
    import base64
    import json as _json
    import re

    monkeypatch.setattr(runner_cmd, "_container_running", lambda ssh, name: True)

    class OkSSH(_FakeSSH):
        def run(self, cmd, stream=False):
            self.commands.append(cmd)
            return 0, "OK", ""

    ssh = OkSSH()
    runner_cmd.configure(ssh, _cfg(), {"docker_socket": "true"})
    cmd = next(c for c in ssh.commands if "_ops_runner_cfg.py" in c)
    args = re.search(r"echo (\S+) \| base64 -d\)", cmd).group(1)
    volumes = _json.loads(_json.loads(base64.b64decode(args))["volumes"])
    assert volumes == ["/cache", "/var/run/docker.sock:/var/run/docker.sock", "/builds:/builds"]
