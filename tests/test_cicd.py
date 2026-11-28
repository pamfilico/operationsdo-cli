"""`operationsdo cicd` — the OPTIONAL [cicd] section: which CI/CD steps a project runs, and what is left.

The section is new; most rcs in the fleet do not have it. The first tests pin that those rcs
keep working: nothing reads the section unless asked, `status` only suggests it (exit 0, no
network), `apply` refuses without touching GitLab.
"""

from __future__ import annotations

import json

import pytest

from sdk_http import FakeApiSdk
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import cicd, runner

BASE = """[DEFAULT]
DROPLET_USER=root
OPERATIONS_API_KEY=ops_test
OPERATIONS_CLIENT_ID=agros-core
OPERATIONS_API_URL=http://localhost:7010
ROOT_DOMAIN=example.com
"""

WITH_CICD = BASE + """
[cicd]
test = on
security = on
build = off
deploy = off
scan_prod = off   ; nothing deployed to scan
runner = group:cirunner1

[production]
DROPLET_IP=
"""

LEGACY = BASE + """
[production]
DROPLET_IP=203.0.113.9
"""

BARE = """DROPLET_IP=203.0.113.9
OPERATIONS_API_KEY=ops_test
OPERATIONS_CLIENT_ID=widgets
"""


def _write(tmp_path, text, name=".operationsdorc"):
    p = tmp_path / name
    p.write_text(text)
    return str(p)


def _facts(**variables):
    return {"error": None, "project": "pamfilico/agros", "shared_runners_enabled": False,
            "runners": [{"description": "cirunner1", "online": True, "runner_type": "group_type"}],
            "variables": {k: {"key": k, "value": v} for k, v in variables.items()}}


APPLIED = dict(CICD_TEST="on", CICD_SECURITY="on", CICD_BUILD="off", CICD_DEPLOY="off",
               CICD_SCAN_PROD="off")


@pytest.fixture
def no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("must not reach operations.do")
    monkeypatch.setattr(cicd, "gitlab_facts", boom)
    monkeypatch.setattr(cicd, "api_for", boom)
    monkeypatch.setattr(runner, "use", boom)


# ── repos WITHOUT the section keep working ────────────────────────────────────

@pytest.mark.parametrize("text", [LEGACY, BARE])
def test_status_without_section_is_a_hint_not_an_error(tmp_path, no_network, text):
    rc = _write(tmp_path, text)
    result = CliRunner().invoke(cli, ["-c", rc, "cicd", "status"], catch_exceptions=False)
    assert result.exit_code == 0
    assert "optional" in result.output and "[cicd]" in result.output


def test_status_json_without_section(tmp_path, no_network):
    rc = _write(tmp_path, LEGACY)
    result = CliRunner().invoke(cli, ["-c", rc, "cicd", "status", "--json"], catch_exceptions=False)
    plan = json.loads(result.output)
    assert result.exit_code == 0 and plan["section"] is False and len(plan["left"]) == 1


def test_apply_without_section_refuses_and_touches_nothing(tmp_path, no_network):
    rc = _write(tmp_path, LEGACY)
    result = CliRunner().invoke(cli, ["-c", rc, "cicd", "apply"])
    assert result.exit_code != 0 and "No [cicd] section" in result.output


def test_section_is_ignored_by_the_target_config(tmp_path):
    """load_config (what every other command uses) must not pick up [cicd] keys."""
    from operations.config import load_config
    from pathlib import Path
    cfg = load_config(Path(_write(tmp_path, WITH_CICD)), "production")
    assert "deploy" not in {k.lower() for k in cfg} and "runner" not in {k.lower() for k in cfg}


def test_read_section_none_for_bare_and_legacy(tmp_path):
    from pathlib import Path
    assert cicd.read_section(Path(_write(tmp_path, BARE))) is None
    assert cicd.read_section(Path(_write(tmp_path, LEGACY, "b"))) is None


# ── the plan ──────────────────────────────────────────────────────────────────

def test_plan_all_applied_nothing_left(tmp_path):
    from pathlib import Path
    sec = cicd.read_section(Path(_write(tmp_path, WITH_CICD)))
    assert sec["scan_prod"] == "off"  # inline comment stripped
    plan = cicd.build_plan({}, sec, _facts(**APPLIED), "rc")
    assert plan["left"] == []
    assert plan["steps"]["deploy"] == {"wanted": "off", "variable": "CICD_DEPLOY", "gitlab": "off",
                                       "applied": True}
    assert plan["runner"]["applied"] is True and plan["runner"]["online"] is True


def test_plan_off_steps_get_no_prerequisites(tmp_path):
    """deploy = off and no droplet: nothing about droplets/DNS/upsert-var may be listed."""
    from pathlib import Path
    sec = cicd.read_section(Path(_write(tmp_path, WITH_CICD)))
    plan = cicd.build_plan({"DROPLET_IP": ""}, sec, _facts(**APPLIED), "rc")
    assert not any("droplet" in i["what"].lower() for i in plan["left"])


def test_plan_missing_variables_and_shared_runners(tmp_path):
    from pathlib import Path
    sec = cicd.read_section(Path(_write(tmp_path, WITH_CICD)))
    facts = _facts(CICD_TEST="on")
    facts["shared_runners_enabled"] = True
    plan = cicd.build_plan({}, sec, facts, "rc")
    whats = " | ".join(i["what"] for i in plan["left"])
    assert "CICD_DEPLOY=off" in whats and "CICD_TEST" not in whats
    assert "shared runners off" in whats


def test_plan_deploy_on_lists_what_a_deploy_needs(tmp_path):
    from pathlib import Path
    sec = cicd.read_section(Path(_write(tmp_path, WITH_CICD.replace("deploy = off", "deploy = on"))))
    plan = cicd.build_plan({"DROPLET_IP": ""}, sec, _facts(**{**APPLIED, "CICD_DEPLOY": "on"}), "rc")
    whats = " | ".join(i["what"] for i in plan["left"])
    assert "build on" in whats and "DROPLET_IP" in whats and "OPERATIONSDORC" in whats


def test_plan_gitlab_unreachable_still_lists_rc_side(tmp_path):
    from pathlib import Path
    sec = cicd.read_section(Path(_write(tmp_path, WITH_CICD)))
    plan = cicd.build_plan({}, sec, {"error": "connection refused"}, "rc")
    assert plan["left"][0]["what"].startswith("GitLab not reachable")
    assert all(s["applied"] is None for s in plan["steps"].values())


def test_unset_steps_default_checks_on_shipping_off():
    steps = cicd.wanted_steps({})
    assert steps["test"] == "on" and steps["security"] == "on"
    assert steps["build"] == "off" and steps["deploy"] == "off" and steps["scan_prod"] == "off"


# ── commands with the section ─────────────────────────────────────────────────

def test_status_exit_codes(tmp_path, monkeypatch):
    rc = _write(tmp_path, WITH_CICD)
    monkeypatch.setattr(cicd, "gitlab_facts", lambda config: _facts(CICD_TEST="on"))
    r = CliRunner().invoke(cli, ["-c", rc, "cicd", "status"], catch_exceptions=False)
    assert r.exit_code == 0 and "Left to do" in r.output and "off by decision" in r.output
    r = CliRunner().invoke(cli, ["-c", rc, "cicd", "status", "--check"], catch_exceptions=False)
    assert r.exit_code == 1
    monkeypatch.setattr(cicd, "gitlab_facts", lambda config: _facts(**APPLIED))
    r = CliRunner().invoke(cli, ["-c", rc, "cicd", "status", "--check"], catch_exceptions=False)
    assert r.exit_code == 0 and "Nothing left" in r.output


def test_apply_sets_variables_and_runner(tmp_path, monkeypatch):
    rc = _write(tmp_path, WITH_CICD)
    puts, modes = {}, []

    class FakeApi(FakeApiSdk):
        def get(self, path):  # every step already has a variable
            return {"variables": [{"key": k, "value": "x"} for k in APPLIED]}

        def put(self, path, body):
            puts[path.rsplit("/", 1)[-1].split("?")[0]] = body

    monkeypatch.setattr(cicd, "api_for", lambda config, quiet=True: FakeApi())
    monkeypatch.setattr(runner, "use", lambda config, mode, cfg=None, dry_run=False: modes.append(mode))
    r = CliRunner().invoke(cli, ["-c", rc, "cicd", "apply"], catch_exceptions=False)
    assert r.exit_code == 0, r.output
    assert {k: v["value"] for k, v in puts.items()} == APPLIED
    assert all(v["protected"] is False and v["masked"] is False for v in puts.values())
    assert modes == ["local"]


def test_apply_creates_a_variable_gitlab_does_not_have_yet(tmp_path, monkeypatch):
    # music_sets 2026-11-28: `e2e = on` was new to the rc; PUT /variables/CICD_E2E answered 404
    # "Variable Not Found" and apply stopped. A step with no variable must be POSTed (created).
    rc = _write(tmp_path, WITH_CICD)
    puts, posts = {}, {}

    class FakeApi(FakeApiSdk):
        def get(self, path):
            return {"variables": [{"key": k, "value": "x"} for k in APPLIED if k != "CICD_SECURITY"]}

        def put(self, path, body):
            puts[path.rsplit("/", 1)[-1].split("?")[0]] = body

        def post(self, path, body=None):
            posts[body["key"]] = body
            return {}

    monkeypatch.setattr(cicd, "api_for", lambda config, quiet=True: FakeApi())
    monkeypatch.setattr(runner, "use", lambda config, mode, cfg=None, dry_run=False: None)
    r = CliRunner().invoke(cli, ["-c", rc, "cicd", "apply"], catch_exceptions=False)
    assert r.exit_code == 0, r.output
    assert "CICD_SECURITY=on (created)" in r.output
    assert posts["CICD_SECURITY"]["value"] == "on"
    assert posts["CICD_SECURITY"]["protected"] is False and posts["CICD_SECURITY"]["masked"] is False
    assert "CICD_SECURITY" not in puts
    assert set(puts) == set(APPLIED) - {"CICD_SECURITY"}


# ── runner commands no longer demand a droplet ────────────────────────────────

def test_runner_use_needs_no_droplet_ip(tmp_path, monkeypatch):
    rc = _write(tmp_path, WITH_CICD)
    seen = []
    monkeypatch.setattr(runner, "use", lambda config, mode, cfg=None, dry_run=False: seen.append(mode))
    r = CliRunner().invoke(cli, ["-c", rc, "gitlab", "runner", "use", "local"], catch_exceptions=False)
    assert r.exit_code == 0, r.output
    assert seen == ["local"]


def test_runner_status_without_droplet_reports_gitlab_side(tmp_path, monkeypatch):
    rc = _write(tmp_path, WITH_CICD)
    seen = []
    monkeypatch.setattr(runner, "status", lambda ssh, config, cfg=None: seen.append(ssh))
    r = CliRunner().invoke(cli, ["-c", rc, "gitlab", "runner", "status"], catch_exceptions=False)
    assert r.exit_code == 0, r.output
    assert seen == [None]
