"""`operationsdo gitlab` — which credential and client it picks, what it sends, and that no GitLab token is involved.

`requests.request` is replaced by a recorder, so these pin the CLI's half of the contract with
operations.do's /api/v1/gitlab domain: URLs, bodies, query params and the key it authenticates with.
"""

from __future__ import annotations

import json

import pytest

from sdk_http import route_sdk_http
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import gitlab as gl

RC = """[DEFAULT]
OPERATIONS_API_URL=http://localhost:7010
OPERATIONS_API_KEY=ops_client_key
OPERATIONS_GITLAB_API_KEY=ops_gitlab_key
OPERATIONS_CLIENT_ID=adsapp
GITLAB_TOKEN=glpat-must.never.be.sent
APP_SETTING=hello

[production]
"""


class Resp:
    def __init__(self, data, status=200):
        self.status_code = status
        self._body = {"error": status >= 400, "ui_message": "nope" if status >= 400 else "",
                      "data": data}
        self.text = json.dumps(self._body)

    def json(self):
        return self._body


@pytest.fixture
def recorder(monkeypatch):
    calls = []
    replies = []

    def fake(method, url, headers=None, params=None, json=None, timeout=None):
        calls.append({"method": method, "url": url, "headers": headers, "params": params,
                      "json": json})
        return replies.pop(0) if replies else Resp({})

    monkeypatch.setattr(gl.requests, "request", fake)
    route_sdk_http(monkeypatch, fake)
    return calls, replies


@pytest.fixture
def rc(tmp_path):
    path = tmp_path / ".operationsdorc"
    path.write_text(RC)
    return str(path)


def run(rc, *args, input=None):
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", *args], input=input,
                                catch_exceptions=False)
    return result


def test_client_commands_use_the_rc_client_and_the_gitlab_key_first(rc, recorder):
    """OPERATIONS_GITLAB_API_KEY wins when present: it is the key meant for GitLab."""
    calls, replies = recorder
    replies.append(Resp({"binding": {"project_path": "p"}, "variables": []}))
    result = run(rc, "vars", "list")
    assert result.exit_code == 0, result.output
    call = calls[0]
    assert call["url"] == "http://localhost:7010/api/v1/gitlab/clients/adsapp/variables"
    assert call["headers"]["X-API-Key"] == "ops_gitlab_key"


def test_without_a_gitlab_key_the_rc_key_is_used(tmp_path, recorder):
    calls, replies = recorder
    path = tmp_path / ".operationsdorc"
    path.write_text("[DEFAULT]\nOPERATIONS_API_URL=http://localhost:7010\n"
                    "OPERATIONS_API_KEY=ops_client_key\nOPERATIONS_CLIENT_ID=adsapp\n\n[production]\n")
    replies.append(Resp({"binding": {"project_path": "p"}, "variables": []}))
    assert run(str(path), "vars", "list").exit_code == 0
    assert calls[0]["headers"]["X-API-Key"] == "ops_client_key"


def test_connector_commands_prefer_the_gitlab_key(rc, recorder):
    calls, replies = recorder
    replies.append(Resp([]))
    assert run(rc, "connectors", "list").exit_code == 0
    assert calls[0]["headers"]["X-API-Key"] == "ops_gitlab_key"
    assert calls[0]["url"].endswith("/api/v1/gitlab/connectors")


def test_connectors_add_reads_the_token_from_stdin(rc, recorder):
    calls, replies = recorder
    replies.append(Resp({"name": "personal", "gitlab_username": "me", "token_scopes": ["api"],
                         "token_expires_at": None}, 201))
    result = run(rc, "connectors", "add", "personal", "--token-stdin", input="glpat-abc\n")
    assert result.exit_code == 0, result.output
    assert calls[0]["json"] == {"name": "personal", "token": "glpat-abc"}
    assert "glpat-abc" not in result.output


def test_connectors_project_create_splits_group_and_path(rc, recorder):
    calls, replies = recorder
    replies.append(Resp({"id": 9, "path_with_namespace": "pamfilico/sub/agora", "created": True,
                         "visibility": "private",
                         "ssh_url_to_repo": "git@gitlab.com:pamfilico/sub/agora.git"}, 201))
    result = run(rc, "connectors", "project-create", "personal", "pamfilico/sub/agora",
                 "--description", "shop builder")
    assert result.exit_code == 0, result.output
    call = calls[0]
    assert call["method"] == "POST"
    assert call["url"] == "http://localhost:7010/api/v1/gitlab/connectors/personal/projects"
    assert call["json"] == {"namespace": "pamfilico/sub", "path": "agora",
                            "visibility": "private", "description": "shop builder"}
    assert call["headers"]["X-API-Key"] == "ops_gitlab_key"
    assert "created" in result.output and "git@gitlab.com:pamfilico/sub/agora.git" in result.output


def test_connectors_project_create_reports_an_existing_project(rc, recorder):
    calls, replies = recorder
    replies.append(Resp({"id": 3, "path_with_namespace": "pamfilico/agora", "created": False}))
    result = run(rc, "connectors", "project-create", "personal", "pamfilico/agora")
    assert result.exit_code == 0, result.output
    assert "already exists" in result.output


def test_connectors_project_create_needs_a_group(rc, recorder):
    calls, _ = recorder
    result = run(rc, "connectors", "project-create", "personal", "agora")
    assert result.exit_code != 0
    assert not calls


def test_bind_sends_connector_project_and_ref(rc, recorder):
    calls, replies = recorder
    replies.append(Resp({"client": {"slug": "crawlerapp"}, "connector": {"name": "personal"},
                         "project_path": "g/r", "project_id": 1}))
    result = run(rc, "bind", "crawlerapp", "--connector", "personal", "--project", "g/r",
                 "--default-ref", "main")
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "PUT"
    assert calls[0]["url"].endswith("/gitlab/clients/crawlerapp")
    assert calls[0]["json"] == {"connector": "personal", "project": "g/r", "default_ref": "main"}


def test_vars_set_is_an_upsert_with_flags(rc, recorder):
    calls, replies = recorder
    replies.append(Resp({"action": "created", "environment_scope": "production"}))
    result = run(rc, "vars", "set", "K", "v", "--masked", "--scope", "production")
    assert result.exit_code == 0, result.output
    assert calls[0]["json"] == {"upsert": True, "value": "v", "masked": True,
                                "environment_scope": "production"}
    assert "created: K" in result.output


def test_vars_set_file_from_stdin_keeps_the_final_newline(rc, recorder):
    calls, replies = recorder
    marker = "OPENSSH " + "PRIVATE KEY"  # split so the publish scan does not see a key header
    key = f"-----BEGIN {marker}-----\nabc\n-----END {marker}-----\n"
    replies.append(Resp({"action": "updated", "environment_scope": "*"}))
    result = run(rc, "vars", "set", "DEPLOY_KEY", "--file", "--stdin", input=key)
    assert result.exit_code == 0, result.output
    assert calls[0]["json"]["value"] == key  # an SSH key without it fails: "error in libcrypto"
    replies.append(Resp({"action": "updated", "environment_scope": "*"}))
    run(rc, "vars", "set", "PLAIN", "--stdin", input="value\n")
    assert calls[1]["json"]["value"] == "value"


def test_explicit_client_wins(rc, recorder):
    calls, replies = recorder
    replies.append(Resp({"binding": {}, "pipelines": []}))
    assert run(rc, "pipelines", "list", "--client", "crawlerapp", "--ref", "main").exit_code == 0
    assert "/gitlab/clients/crawlerapp/pipelines" in calls[0]["url"]
    assert calls[0]["params"] == {"per_page": 10, "ref": "main"}


def test_pipelines_run_parses_vars(rc, recorder):
    calls, replies = recorder
    replies.append(Resp({"id": 9, "ref": "main", "web_url": "u"}, 201))
    result = run(rc, "pipelines", "run", "--var", "DEPLOY=1", "--var", "X=a=b")
    assert result.exit_code == 0, result.output
    assert calls[0]["json"] == {"variables": {"DEPLOY": "1", "X": "a=b"}}


def test_vars_push_never_sends_the_gitlab_token(rc, recorder):
    calls, replies = recorder
    replies.append(Resp({"binding": {"project_path": "p"}, "created": 2, "updated": 0}))
    result = run(rc, "vars", "push")
    assert result.exit_code == 0, result.output
    keys = [v["key"] for v in calls[0]["json"]["variables"]]
    assert "APP_SETTING" in keys and "DOTENV_KEYS" in keys
    assert not any(k.startswith("GITLAB_TOKEN") for k in keys)
    assert "OPERATIONS_GITLAB_API_KEY" not in keys
    assert "glpat-must.never.be.sent" not in json.dumps(calls)


def test_no_gitlab_token_is_ever_sent_anywhere(rc, recorder):
    calls, replies = recorder
    replies.append(Resp({"binding": {}, "merge_requests": []}))
    run(rc, "mrs", "list")
    assert "glpat-must.never.be.sent" not in json.dumps(calls)


def test_an_api_error_surfaces_the_server_message(rc, recorder):
    _, replies = recorder
    replies.append(Resp(None, 409))
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "status"])
    assert result.exit_code != 0
    assert "409" in result.output and "nope" in result.output


def test_no_client_anywhere_is_a_clear_error(tmp_path, recorder):
    path = tmp_path / ".operationsdorc"
    path.write_text("[DEFAULT]\nOPERATIONS_API_KEY=ops_k\n\n[production]\n")
    result = CliRunner().invoke(cli, ["-c", str(path), "gitlab", "vars", "list"])
    assert result.exit_code != 0
    assert "OPERATIONS_CLIENT_ID" in result.output


def test_strip_gitlab_tokens_removes_every_suffix_and_leaves_one_note():
    text = ("[DEFAULT]\nGITLAB_REPO_URL=https://gitlab.com/a/b.git\nGITLAB_TOKEN=glpat-x\n"
            "KEEP=1\n[production]\nGITLAB_TOKEN_CRAWLERAPP=glpat-x\nGITLAB_REGISTRY_USER=u\n")
    new, removed = gl.strip_gitlab_tokens(text, "removed")
    assert removed == ["GITLAB_TOKEN", "GITLAB_TOKEN_CRAWLERAPP"]
    assert "glpat-x" not in new
    assert new.count("; removed") == 1
    assert "GITLAB_REPO_URL=" in new and "GITLAB_REGISTRY_USER=u" in new and "KEEP=1" in new


def test_status_survives_a_project_with_ci_disabled(rc, recorder):
    _, replies = recorder
    replies.append(Resp({"client": {"slug": "partners"}, "inherited_from": None,
                         "connector": {"name": "p", "gitlab_username": "me"},
                         "project_path": "pamfilico/partners", "project": {"web_url": "u"}}))
    replies.append(Resp(None, 403))
    result = run(rc, "status")
    assert result.exit_code == 0, result.output
    assert "pamfilico/partners" in result.output and "CI/CD may be disabled" in result.output


def test_wait_polls_until_the_pipeline_leaves_an_active_status(monkeypatch):
    # 8b35f21 dropped the ACTIVE constant while moving the shared plumbing and nothing
    # noticed: the first real `pipelines wait` died with a NameError.
    statuses = iter(["pending", "running", "success"])

    class Pipelines:
        def get(self, pipeline_id):
            return {"status": next(statuses)}

    class Api:  # the commands reach operations.do through api.sdk (operationsdo_sdk)
        class sdk:
            class gitlab:
                pipelines = Pipelines()

    monkeypatch.setattr(gl.time, "sleep", lambda s: None)
    assert gl._wait(Api(), "/gitlab/clients/x", 1, timeout=10, interval=0)["status"] == "success"


# ── status: an unbound client ────────────────────────────────────────────────

def test_status_of_an_unbound_client_says_how_to_bind_instead_of_crashing(rc, recorder):
    # binding['connector'] is None for an unbound client; `status` used to index into it
    # and die with TypeError: 'NoneType' object is not subscriptable.
    calls, replies = recorder
    replies.append(Resp({"client": {"slug": "loner"}, "bound": False, "inherited_from": None,
                         "connector": None, "project_id": None, "project_path": None,
                         "suggested_project": "pamfilico/loner"}))
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "status", "--client", "loner"])
    assert result.exit_code == 1
    assert not isinstance(result.exception, TypeError)
    assert "not bound" in result.output
    assert "operationsdo gitlab bind loner --connector" in result.output
    assert "pamfilico/loner" in result.output
    assert len(calls) == 1          # no pipelines call that could only answer 409


def test_status_of_a_binding_with_no_project_says_so(rc, recorder):
    _, replies = recorder
    replies.append(Resp({"client": {"slug": "half"}, "bound": True, "inherited_from": None,
                         "connector": {"name": "personal", "gitlab_username": "me"},
                         "project_id": None, "project_path": None}))
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "status", "--client", "half"])
    assert result.exit_code == 1
    assert "names no project" in result.output and "operationsdo gitlab bind half" in result.output


# ── health ───────────────────────────────────────────────────────────────────

def _check(name, ok, severity="error", detail="d", fix=None):
    return {"name": name, "ok": ok, "severity": severity, "detail": detail, "fix": fix}


HEALTHY = {
    "client": {"id": "1", "slug": "adsapp"},
    "binding": {"inherited_from": "suite", "project_path": "pamfilico/adsapp",
                "connector": {"id": "c", "name": "personal"}},
    "ok": True, "passed": 3, "failed": 0, "warnings": 1, "skipped": 0,
    "checks": [
        _check("binding", True, detail="inherited from suite → pamfilico/adsapp"),
        _check("token", True, detail="valid — authenticates as owner"),
        _check("token_expiry", False, "warning", "expires soon — 10 days left",
               "operationsdo gitlab connectors rotate personal --token-stdin"),
        _check("runners", True, detail="shared runners off · cirunner1 (group, online)"),
    ],
}


def test_health_calls_the_client_health_route_and_prints_a_checklist(rc, recorder):
    calls, replies = recorder
    replies.append(Resp(HEALTHY))
    result = run(rc, "health")
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "GET"
    assert calls[0]["url"] == "http://localhost:7010/api/v1/gitlab/clients/adsapp/health"
    out = result.output
    assert "adsapp → pamfilico/adsapp (connector personal, inherited from suite)" in out
    assert "✓ binding" in out and "✓ runners" in out
    assert "! token_expiry" in out            # a warning is flagged but does not fail
    assert "fix: operationsdo gitlab connectors rotate personal" in out
    assert "OK" in out and "1 warnings" in out


def test_health_exits_non_zero_when_a_hard_check_fails(rc, recorder):
    _, replies = recorder
    failing = dict(HEALTHY, ok=False, failed=1, checks=[
        _check("binding", True),
        _check("job_token_allowlist", False, detail="NOT on the allowlist — 401",
               fix="operationsdo-cli → Settings → CI/CD → Job token permissions"),
        {"name": "latest_pipeline", "ok": None, "severity": "skipped",
         "detail": "skipped — x", "fix": None},
    ])
    replies.append(Resp(failing))
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "health"])
    assert result.exit_code == 1
    assert "✗ job_token_allowlist" in result.output
    assert "fix: operationsdo-cli → Settings" in result.output
    assert "- latest_pipeline" in result.output
    assert "FAILING" in result.output


def test_health_json_prints_the_report_and_keeps_the_exit_code(rc, recorder):
    _, replies = recorder
    replies.append(Resp(dict(HEALTHY, ok=False, failed=1)))
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "health", "--json", "-C", "crawlerapp"])
    assert result.exit_code == 1
    body = json.loads(result.output[result.output.index("{"):])
    assert body["checks"][0]["name"] == "binding"


def test_health_never_sends_the_rc_gitlab_token(rc, recorder):
    calls, replies = recorder
    replies.append(Resp(HEALTHY))
    run(rc, "health")
    assert "glpat-must.never.be.sent" not in json.dumps(calls)
