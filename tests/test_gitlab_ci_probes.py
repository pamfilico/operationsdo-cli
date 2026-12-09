"""`gitlab pipelines timeline`, `gitlab runner jobs-of`, `gitlab runner activity`, `gitlab runner rename`:
what each sends to operations.do and what it prints."""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

from sdk_http import sdk_over
from operations.cli import cli
from operations.commands import gitlab as gl
from operations.commands import gitlab_runner

RC = """[DEFAULT]
OPERATIONS_API_KEY=ops_test
OPERATIONS_CLIENT_ID=widgets
OPERATIONS_API_URL=http://localhost:7010

[production]
"""

RUNNER = {"id": 501, "description": "ci-box"}

TIMELINE = {
    "pipeline": {"id": 77, "ref": "main", "status": "success", "created_at": "2026-12-09T10:00:30Z"},
    "jobs": [
        {"id": 1, "name": "test", "stage": "test", "status": "success", "created_at": "2026-12-09T10:00:30Z",
         "queued_at": "2026-12-09T10:01:04Z", "started_at": "2026-12-09T10:04:24Z",
         "finished_at": "2026-12-09T10:06:00Z", "queued_duration": 200.0, "duration": 96.0, "runner": RUNNER},
        {"id": 2, "name": "later", "stage": "deploy", "status": "created", "created_at": "2026-12-09T10:00:30Z",
         "queued_at": None, "started_at": None, "finished_at": None, "queued_duration": None,
         "duration": None, "runner": None},
    ],
}

JOBS = [
    {"id": 9002, "project": "group/web", "name": "build", "stage": "build", "status": "success", "own": True,
     "created_at": "2026-12-09T10:05:00Z", "started_at": "2026-12-09T10:05:10Z",
     "finished_at": "2026-12-09T10:07:00Z", "duration": 110.0, "queued_duration": 10.0, "runner": RUNNER,
     "ref": "main", "pipeline_id": 77, "web_url": "u"},
    {"id": 8001, "project": "other/app", "name": "deploy", "stage": "deploy", "status": "success", "own": False,
     "created_at": "2026-12-09T09:59:50Z", "started_at": "2026-12-09T10:00:00Z",
     "finished_at": "2026-12-09T10:01:00Z", "duration": 60.0, "queued_duration": 10.0, "runner": RUNNER},
]

ACTIVITY = {
    "window": {"since": "2026-12-09T10:00:00Z", "until": "2026-12-09T10:07:00Z"},
    "pipeline": 77, "project_jobs": 2,
    "runners": [
        {"runner": {"id": 501, "description": "ci-box", "type": "group_type", "online": True, "paused": False},
         "jobs": list(reversed(JOBS)), "truncated": False,
         "idle_gaps": [{"from": "2026-12-09T10:01:00Z", "to": "2026-12-09T10:04:24Z", "seconds": 204.0,
                        "waiting_seconds": 200.0,
                        "waiting": [{"id": 1, "name": "test", "pipeline_id": 77,
                                     "queued_since": "2026-12-09T10:01:04Z"}]},
                       {"from": "2026-12-09T10:07:00Z", "to": "2026-12-09T10:09:00Z", "seconds": 120.0,
                        "waiting_seconds": 0, "waiting": []}]},
        {"runner": {"id": 9, "description": "shared", "type": "instance_type", "online": True, "paused": False},
         "jobs": [], "idle_gaps": [], "truncated": False, "skipped": "a GitLab shared runner"},
    ],
    "summary": {"runners": [{"id": 501, "description": "ci-box", "jobs": 2, "idle_seconds": 324.0,
                             "idle_while_waiting_seconds": 200.0, "gaps_with_waiting": 1}],
                "idle_while_waiting_seconds": 200.0},
}


class FakeApi:
    """Stands in for the CLI's Api: records (METHOD, path, body) and answers by path."""

    client_id = None

    def __init__(self):
        self.calls = []

    @property
    def sdk(self):
        client = sdk_over(self, self.client_id)
        fake = self

        def request(method, path, *, json_body=None, params=None, timeout=None):
            from urllib.parse import urlencode
            fake.calls.append((method, path + ("?" + urlencode(params) if params else ""), json_body))
            return fake.answer(method, path)

        client._transport.request = request
        return client

    def answer(self, method, path):
        if path.endswith("/timeline"):
            return TIMELINE
        if path.endswith("/runners/activity"):
            return ACTIVITY
        if path.endswith("/jobs"):
            return JOBS
        if method == "PATCH":
            return {"id": "m-1", "name": "ci3", "previous_name": "ci3-old", "droplet_renamed": True}
        return {}


@pytest.fixture
def api(monkeypatch):
    fake = FakeApi()
    monkeypatch.setattr(gitlab_runner, "api_for", lambda config, *a, **kw: fake)
    monkeypatch.setattr(gl, "api_for", lambda config, *a, **kw: fake)
    return fake


@pytest.fixture
def rc(tmp_path):
    path = tmp_path / ".operationsdorc"
    path.write_text(RC)
    return str(path)


def run(rc, *args):
    return CliRunner().invoke(cli, ["-c", rc, "gitlab", *args], catch_exceptions=False)


# ── pipelines timeline ───────────────────────────────────────────────────────
def test_timeline_prints_start_end_waited_runner_stage_name_status(rc, api):
    result = run(rc, "pipelines", "timeline", "77")
    assert result.exit_code == 0, result.output
    assert api.calls == [("GET", "/gitlab/clients/widgets/pipelines/77/timeline", None)]
    lines = result.output.splitlines()
    assert lines[0].startswith("#77")
    row = next(line for line in lines if " test " in line)
    assert "10:04:24-10:06:00" in row and "3m20s" in row and "ci-box" in row and "success" in row
    unstarted = next(line for line in lines if "later" in line)
    assert "not started" in unstarted and "created" in unstarted


def test_timeline_json_is_the_raw_answer(rc, api):
    result = run(rc, "pipelines", "timeline", "77", "--json")
    assert json.loads(result.output) == TIMELINE


# ── runner jobs-of ───────────────────────────────────────────────────────────
def test_jobs_of_sends_the_window_and_prints_by_start(rc, api):
    result = run(rc, "runner", "jobs-of", "501", "--since", "2h", "--until", "2026-12-09T12:00:00Z")
    assert result.exit_code == 0, result.output
    assert api.calls == [("GET", "/gitlab/clients/widgets/runners/501/jobs?since=2h&until=2026-12-09T12%3A00%3A00Z",
                          None)]
    body = result.output.splitlines()[1:]
    assert "deploy" in body[0] and "other/app" in body[0]      # 10:00 before 10:05
    assert "build" in body[1] and "group/web" in body[1] and "10:05:10-10:07:00" in body[1]


def test_jobs_of_defaults_to_two_hours_and_dumps_json(rc, api):
    result = run(rc, "runner", "jobs-of", "501", "--json")
    assert api.calls[0][1].endswith("/runners/501/jobs?since=2h")
    assert json.loads(result.output) == JOBS


# ── runner activity ──────────────────────────────────────────────────────────
def test_activity_flags_gaps_where_jobs_waited(rc, api):
    result = run(rc, "runner", "activity", "--since", "2h", "--pipeline", "77")
    assert result.exit_code == 0, result.output
    assert api.calls == [("GET", "/gitlab/clients/widgets/runners/activity?since=2h&pipeline=77", None)]
    out = result.output
    assert "runner 501  ci-box  (group_type, online)" in out
    assert "10:01:00-10:04:24  idle 3m24s — idle while 1 job waited (3m20s): test #1" in out
    assert "10:07:00-10:09:00  idle 2m00s" in out and "idle 2m00s —" not in out
    assert "skipped: a GitLab shared runner" in out
    assert "Idle while jobs waited:" in out and "3m20s in 1 gap(s)" in out
    # events in time order: the other project's job, the gap, then ours
    assert out.index("other/app") < out.index("10:01:00-10:04:24") < out.index("group/web")


def test_activity_without_options_sends_no_query_and_dumps_json(rc, api):
    result = run(rc, "runner", "activity", "--json")
    assert api.calls == [("GET", "/gitlab/clients/widgets/runners/activity", None)]
    assert json.loads(result.output)["summary"]["idle_while_waiting_seconds"] == 200.0


# ── runner rename ────────────────────────────────────────────────────────────
def test_rename_patches_the_machine(rc, api):
    result = run(rc, "runner", "rename", "m-1", "ci3")
    assert result.exit_code == 0, result.output
    assert api.calls == [("PATCH", "/gitlab/clients/widgets/runner-machines/m-1", {"name": "ci3"})]
    result = run(rc, "runner", "rename", "m-1", "ci3", "--droplet")
    assert api.calls[1] == ("PATCH", "/gitlab/clients/widgets/runner-machines/m-1",
                            {"name": "ci3", "droplet": True})
    assert "ci3-old -> ci3 (droplet too)" in result.output
