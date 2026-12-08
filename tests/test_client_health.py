"""`operationsdo client <client> health …`: what it asks of operations.do, what it prints, how it exits."""

import json

import pytest
import requests
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import client_health
from sdk_http import route_sdk_http

IP = "198.51.100.10"


def app(name="Shop", level="up", status=200):
    return {"client": name.lower(), "name": name, "level": level, "checked_at": "2026-12-07T10:00:00+00:00", "problems": [], "todo": [],
            "addresses": [{"url": "https://shop.example.com/api/health", "status": status, "ms": 68, "error": None}],
            "containers": {"healthy": 1, "total": 1, "memory_mb": 164, "memory_limit_mb": 512, "items": [
                {"name": "shop_backend", "level": "up", "note": None, "up_seconds": 7200, "memory_mb": 164}]},
            "certificate": {"host": "shop.example.com", "ends_at": "2027-03-06", "days_left": 89}}


MACHINE = {"name": "box-1", "ip": IP, "level": "up", "reachable": True, "cpu": {"percent": 14}, "disk": {"percent": 15},
           "memory": {"percent": 52, "docker_mb": 1461}, "edge": {"running": True, "up_seconds": 129600}}
TODO = {"code": "restart", "subject": "box-1", "message": "Restart to finish security updates"}


def suite(level="up", **machine):
    return {"view": "machines", "level": level, "checked_at": "2026-12-07T10:00:00+00:00", "problems": [], "todo": [TODO], "elsewhere": [],
            "machines": [{**MACHINE, "apps": [app(), app("Blog", level)], "hidden_apps": 1, **machine}]}


def run(monkeypatch, *args, answers, **kw):
    calls, answers = [], list(answers)

    def fake(method, url, headers=None, params=None, json=None, timeout=None, **_):
        calls.append((method, url.split("/api/v1/clients", 1)[1], json or None, params or None))
        response = requests.Response()
        response.status_code = 200
        response._content = __import__("json").dumps({"error": False, "data": answers.pop(0)}).encode()
        return response

    route_sdk_http(monkeypatch, fake)
    monkeypatch.setattr(client_health.time, "sleep", lambda _s: None)
    return CliRunner().invoke(cli, ["client", *args, "--token", "ops_x", "--api-url", "https://ops.example.com"], **kw), calls


def test_a_suite_lists_machines_and_apps_and_exits_0(monkeypatch):
    r, calls = run(monkeypatch, "mysuite", "health", answers=[suite()])
    assert r.exit_code == 0, r.output
    assert calls == [("POST", "/mysuite/live-health", None, None)]
    for text in ("everything is up · 3 apps on 1 machine", "cpu 14%", "docker 1.4 GB", "Shop", "89 days", "1 app this key may not see", "Restart to finish"):
        assert text in r.output


@pytest.mark.parametrize("flags,answer,code", [((), suite("down"), 1), (("--strict",), suite(), 1), (("--saved",), suite(), 0)])
def test_exit_codes(monkeypatch, flags, answer, code):
    r, calls = run(monkeypatch, "mysuite", "health", *flags, answers=[answer])
    assert r.exit_code == code and calls[0][0] == ("GET" if "--saved" in flags else "POST")


def test_one_app_down(monkeypatch):
    a = app(level="down", status=502)
    r, _ = run(monkeypatch, "shop", "health", answers=[{"view": "app", "level": "down", "app": a, "machine": {**MACHINE, "other_apps": 5},
               "problems": [{"level": "down", "subject": "Shop", "message": "it answers 502"}], "todo": []}])
    assert r.exit_code == 1 and "Shop is down · on box-1" in r.output and "shared with 5 other apps" in r.output and "502" in r.output


def test_json_is_the_raw_result(monkeypatch):
    r, _ = run(monkeypatch, "mysuite", "health", "--json", answers=[suite()])
    assert json.loads(r.output[r.output.index("{"):]) == suite()


WATCH = {"client": "mysuite", "enabled": True, "every_minutes": 5, "notify_email": False, "weekly_email": True, "weekly_day": 0,
         "weekly_time": "09:00", "timezone": "UTC", "email_to": "me@example.com", "covered_by": None}


def test_watch_shows_and_changes(monkeypatch):
    r, calls = run(monkeypatch, "mysuite", "health", "watch", answers=[WATCH])
    assert calls[0][0] == "GET" and "goes down  off" in r.output and "mon 09:00" in r.output
    _, calls = run(monkeypatch, "mysuite", "health", "watch", "--every", "5", "--no-email", "--weekly", "Mon 9:00", "--to", "me@example.com", answers=[WATCH])
    assert calls[0][:3] == ("PUT", "/mysuite/live-health/watch", {"weekly_email": True, "weekly_day": 0, "weekly_time": "09:00",
                                                                  "every_minutes": 5, "notify_email": False, "email_to": "me@example.com"})
    _, calls = run(monkeypatch, "mysuite", "health", "watch", "--off", answers=[WATCH])
    assert calls[0][2] == {"enabled": False}
    r, calls = run(monkeypatch, "mysuite", "health", "watch", "--weekly", "someday", answers=[])
    assert r.exit_code == 2 and calls == []


def test_incidents(monkeypatch):
    row = {"subject": "Shop", "message": "it answers 502", "level": "down", "started_at": "2026-12-07T10:00:00+00:00", "ended_at": None}
    r, calls = run(monkeypatch, "shop", "health", "incidents", "--open", answers=[{"incidents": [row]}])
    assert calls[0][3] == {"open": "1", "limit": 20} and "Shop: it answers 502" in r.output


def test_restart_needs_the_name_and_waits_for_the_apps(monkeypatch):
    r, calls = run(monkeypatch, "mysuite", "health", "restart", "box-1", answers=[suite()], input="box-2\n")
    assert r.exit_code == 1 and len(calls) == 1 and "Nothing was restarted" in r.output
    busy, done = suite(restart={"state": "running"}), suite(restart={"state": "done", "message": "box-1 restarted and its 3 apps answer."})
    r, calls = run(monkeypatch, "mysuite", "health", "restart", "box-1", answers=[suite(), {}, busy, done], input="box-1\n")
    assert r.exit_code == 0, r.output
    assert "takes 3 apps offline" in r.output and "its 3 apps answer" in r.output
    assert calls[1][:3] == ("POST", f"/mysuite/live-health/machines/{IP}/restart", {"confirm": "box-1"})


def cleaned(state="done", enabled=True, message="40 old image versions removed, 34.6 GB free."):
    return {"enabled": enabled, "every_hours": 24, "can_edit": True,
            "last": {"state": state, "at": "2026-12-08T10:00:00+00:00", "message": message}}


def test_cleanup_lists_and_sets_the_schedule(monkeypatch):
    r, calls = run(monkeypatch, "mysuite", "health", "cleanup", answers=[suite(cleanup=cleaned(enabled=False))])
    assert r.exit_code == 0 and len(calls) == 1 and "off" in r.output and "34.6 GB free" in r.output
    r, calls = run(monkeypatch, "mysuite", "health", "cleanup", "box-1", "--every", "24", answers=[suite(), {"cleanup": cleaned()}])
    assert r.exit_code == 0 and "every day" in r.output
    assert calls[1][:3] == ("PUT", f"/mysuite/live-health/machines/{IP}/cleanup", {"enabled": True, "every_hours": 24})
    for args in (("--now",), ("box-1", "--off", "--now")):
        r, calls = run(monkeypatch, "mysuite", "health", "cleanup", *args, answers=[])
        assert r.exit_code == 2 and calls == []


@pytest.mark.parametrize("state, code", [("done", 0), ("skipped", 1), ("failed", 1)])
def test_cleanup_now_waits_for_the_result(monkeypatch, state, code):
    r, calls = run(monkeypatch, "mysuite", "health", "cleanup", "box-1", "--now",
                   answers=[suite(), {}, suite(cleanup=cleaned("running")), suite(cleanup=cleaned(state))])
    assert r.exit_code == code, r.output
    assert calls[1][:2] == ("POST", f"/mysuite/live-health/machines/{IP}/cleanup") and "34.6 GB free" in r.output
