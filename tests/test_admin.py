"""`operationsdo admin token|apps delete` — a temporary `*` key minted on the production host over SSH.

Pins: what runs on the host (the internal route, inside the backend container, the owner/minutes/reason
body), that the key reaches the child command only through the environment and is never printed, and
that `apps delete` backs up each spec, refuses an app on a custom domain, and deletes by app id.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import admin

RC = """[DEFAULT]
OPERATIONS_API_URL=https://api.example.com
OPERATIONS_OWNER_EMAIL=owner@example.com

[production]
DROPLET_IP=192.0.2.10
DROPLET_USER=root
"""
KEY = "ops_" + "a1" * 16


class FakeSSH:
    calls: list = []
    reply = {"error": False, "data": {"key": KEY, "key_prefix": KEY[:12], "expires_at": "2026-12-04T01:00:00+00:00",
                                      "scopes": ["*"]}}

    def __init__(self, **kw):
        self.kw = kw

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, cmd, stream=False):
        FakeSSH.calls.append(cmd)
        return (0, json.dumps(FakeSSH.reply), "") if not FakeSSH.reply.get("error") else (1, json.dumps(FakeSSH.reply), "")


class FakeApi:
    def __init__(self, apps, specs):
        self.apps, self.specs, self.calls = apps, specs, []

    def get(self, path, **kw):
        self.calls.append(("GET", path))
        if path == "/do/apps":
            return self.apps
        return self.specs[path.split("/")[3]]

    def delete(self, path, **kw):
        self.calls.append(("DELETE", path))
        return {}


@pytest.fixture
def rc(tmp_path, monkeypatch):
    FakeSSH.calls = []
    monkeypatch.setattr(admin, "SSHConnection", FakeSSH)
    monkeypatch.setattr(admin, "load_private_key", lambda config: None)
    path = tmp_path / "myapp.operationsdorc"
    path.write_text(RC)
    return str(path)


def run(rc, *args):
    return CliRunner().invoke(cli, ["-c", rc, "-t", "production", "admin", *args])


def test_token_mints_on_the_host_and_hands_the_key_to_the_command_only(rc, monkeypatch):
    seen = {}
    monkeypatch.setattr(admin.subprocess, "call", lambda cmd, env: seen.update(cmd=cmd, env=env) or 0)
    result = run(rc, "token", "--reason", "clean up", "--minutes", "10", "--", "echo", "hi")
    assert result.exit_code == 0, result.output + result.stderr
    host_cmd = FakeSSH.calls[0]
    assert "docker exec -i operationsdo_backend python -c" in host_cmd
    assert '"owner_email": "owner@example.com"' in host_cmd and '"minutes": 10' in host_cmd
    assert "/api/v1/internal/keys/temporary" in host_cmd
    assert seen["cmd"] == ["echo", "hi"]
    assert seen["env"]["OPERATIONS_API_KEY"] == KEY and seen["env"]["OPERATIONS_ADMIN_TOKEN"] == KEY
    assert KEY not in result.output and KEY not in result.stderr          # never printed
    assert KEY[:12] in result.stderr                                       # the prefix is


def test_a_refusal_on_the_host_is_an_error(rc, monkeypatch):
    monkeypatch.setattr(FakeSSH, "reply", {"error": True, "ui_message": "Internal API is not configured."})
    result = run(rc, "token", "--reason", "x y z", "--", "true")
    assert result.exit_code != 0 and "Internal API is not configured" in (result.output + result.stderr)


def test_minutes_are_capped_at_60(rc):
    assert run(rc, "token", "--reason", "x y z", "--minutes", "61", "--", "true").exit_code != 0


def test_apps_delete_backs_up_the_spec_then_deletes_by_id(rc, tmp_path, monkeypatch):
    api = FakeApi([{"name": "myapp-web", "digitalocean_app_id": "app-1"}, {"name": "other", "digitalocean_app_id": "app-2"}],
                  {"app-1": {"spec": {"name": "myapp-web", "services": []}}})
    monkeypatch.setattr(admin, "api_for", lambda config, token=None: api)
    out = tmp_path / "backups"
    result = run(rc, "apps", "delete", "myapp-web", "--reason", "moved", "--backup-dir", str(out))
    assert result.exit_code == 0, result.output + result.stderr
    assert api.calls == [("GET", "/do/apps"), ("GET", "/do/apps/app-1/spec"), ("DELETE", "/do/apps/app-1")]
    [backup] = list(out.iterdir())
    assert json.loads(backup.read_text())["spec"]["name"] == "myapp-web"


def test_apps_delete_refuses_an_app_on_a_custom_domain(rc, tmp_path, monkeypatch):
    api = FakeApi([{"name": "myapp-web", "digitalocean_app_id": "app-1"}],
                  {"app-1": {"spec": {"domains": [{"domain": "example.com"}]}}})
    monkeypatch.setattr(admin, "api_for", lambda config, token=None: api)
    result = run(rc, "apps", "delete", "myapp-web", "--reason", "moved", "--backup-dir", str(tmp_path))
    assert result.exit_code != 0 and "example.com" in (result.output + result.stderr)
    assert ("DELETE", "/do/apps/app-1") not in api.calls


def test_apps_delete_names_unknown_apps_before_touching_anything(rc, monkeypatch):
    api = FakeApi([{"name": "other", "digitalocean_app_id": "app-2"}], {})
    monkeypatch.setattr(admin, "api_for", lambda config, token=None: api)
    result = run(rc, "apps", "delete", "myapp-web", "--reason", "moved")
    assert result.exit_code != 0 and "myapp-web" in (result.output + result.stderr)
    assert api.calls == [("GET", "/do/apps")]


def test_apps_delete_reads_operations_do_list_shape(rc, tmp_path, monkeypatch):
    """GET /do/apps answers {"apps": [{"id": <do id>, "spec": {"name": …}}], "projects": […]}."""
    api = FakeApi({"apps": [{"id": "do-9", "spec": {"name": "myapp-web"}}], "projects": []},
                  {"do-9": {"spec": {"name": "myapp-web"}}})
    monkeypatch.setattr(admin, "api_for", lambda config, token=None: api)
    result = run(rc, "apps", "delete", "myapp-web", "--reason", "moved", "--backup-dir", str(tmp_path))
    assert result.exit_code == 0, result.output + result.stderr
    assert ("DELETE", "/do/apps/do-9") in api.calls
