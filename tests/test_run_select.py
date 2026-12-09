"""`operationsdo run --<group>[:<part>...]` — run only some services; `--` reaches `compose up`."""
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from operations.commands import run as run_mod
from operations.commands.run import resolve, run_cmd, run_groups, select_services, split_selection

SERVICES = ["caddy", "redis", "backend", "frontend", "backend-worker", "core-jobs-worker", "aiservice",
            "scraper-backend", "scraper-worker", "scraper-jobs-worker", "scraper-api",
            "scraper-serper-worker"]

RC = """\
[development]
RUN_ALIAS = dev
DEPLOYMENT=none
COMPOSE_FILE=compose/dev.yml
APP_DOMAIN=shopapp.local
SECRET_KEY=dev
RUN_GROUP_CORE=backend frontend worker=backend-worker jobs=core-jobs-worker aiservice
"""


def _groups(control=None, wanted=("core", "scraper")):
    return run_groups(control or {"RUN_GROUP_CORE": "backend frontend worker=backend-worker jobs=core-jobs-worker"},
                      SERVICES, set(wanted))


# ── parsing ──────────────────────────────────────────────────────────────────────────────────────


def test_bare_names_are_rc_then_section_then_group():
    sections = ["development", "staging-local"]
    assert split_selection(["suite", "staging-local", "core:backend", "scraper"], {"suite"}, sections) == \
        ("suite", "staging-local", ["core:backend", "scraper"])
    assert split_selection(["dev"], set(), sections, {"dev": "development"}) == (None, "development", [])
    assert split_selection(["local"], set(), [*sections, "local"]) == (None, "local", [])
    # a colon is always a selection, even when its first word is a section's name
    assert split_selection(["development:x"], set(), sections) == (None, None, ["development:x"])
    with pytest.raises(click.UsageError, match="One section per run"):
        split_selection(["dev", "staging-local"], set(), sections, {"dev": "development"})


def test_double_dash_survives_click():
    """Click eats the first bare `--`; what follows must still reach `compose up`, and `-d` after it is
    compose's, not run's --detach."""
    ctx = run_cmd.make_context("run", ["--dev", "--", "--no-deps", "-d", "backend"])
    assert ctx.params["args"] == ("--dev",)
    assert ctx.params["detach"] is False
    assert ctx.meta["run_passthrough"] == ["--no-deps", "-d", "backend"]


# ── groups and parts ─────────────────────────────────────────────────────────────────────────────


def test_a_configured_group_and_its_parts():
    g = _groups()
    assert select_services(["core"], g, SERVICES) == ["backend", "frontend", "backend-worker", "core-jobs-worker"]
    assert select_services(["core:backend:worker"], g, SERVICES) == ["backend", "backend-worker"]
    assert select_services(["core:jobs"], g, SERVICES) == ["core-jobs-worker"]


def test_an_unconfigured_group_is_its_name_prefix():
    g = _groups()
    assert select_services(["scraper:backend"], g, SERVICES) == ["scraper-backend"]
    assert select_services(["scraper:serper-worker"], g, SERVICES) == ["scraper-serper-worker"]
    assert select_services(["scraper:backend:api"], g, SERVICES) == ["scraper-backend", "scraper-api"]
    assert len(select_services(["scraper"], g, SERVICES)) == 5


def test_several_selections_keep_order_and_drop_repeats():
    g = _groups()
    assert select_services(["core:backend", "scraper:backend", "core:backend"], g, SERVICES) == \
        ["backend", "scraper-backend"]


def test_ambiguous_and_unknown_parts_name_the_choices():
    g = _groups()
    # scraper-worker is the exact <group>-<part> match, so it wins over the other *-worker services
    assert select_services(["scraper:worker"], g, SERVICES) == ["scraper-worker"]
    with pytest.raises(click.UsageError, match="'nope' matches nothing.*worker \\(= backend-worker\\)"):
        select_services(["core:nope"], g, SERVICES)
    g2 = run_groups({"RUN_GROUP_X": "a-worker b-worker"}, ["a-worker", "b-worker"], {"x"})
    with pytest.raises(click.UsageError, match="matches several: a-worker, b-worker"):
        select_services(["x:worker"], g2, ["a-worker", "b-worker"])


def test_unknown_group_and_stale_group_are_refused():
    with pytest.raises(click.UsageError, match="no group 'shop'.*RUN_GROUP_SHOP"):
        select_services(["shop"], _groups(wanted=("shop",)), SERVICES)
    g = run_groups({"RUN_GROUP_CORE": "backend gone"}, SERVICES, {"core"})
    with pytest.raises(click.UsageError, match="do not define: gone"):
        select_services(["core"], g, SERVICES)


def test_run_group_keys_are_control_not_container_env(tmp_path):
    rc = tmp_path / "app.operationsdorc"
    rc.write_text(RC)
    plan = resolve(rc, "development", is_example=False)
    assert "RUN_GROUP_CORE" not in plan.env
    assert plan.control["RUN_GROUP_CORE"].startswith("backend frontend")


# ── end to end (dry run: commands are printed, not executed) ────────────────────────────────────


def _invoke(tmp_path, monkeypatch, *args, rc=RC):
    ops = tmp_path / "devops" / "operationsdo"
    ops.mkdir(parents=True)
    (ops / "app.operationsdorc").write_text(rc)
    cfg = {"name": "app", "services": {s: {} for s in SERVICES}, "networks": {}}
    monkeypatch.setattr(run_mod.Compose, "config", lambda self, all_profiles=False: cfg)
    monkeypatch.setattr(run_mod, "port_holder", lambda port, ignore: "")
    monkeypatch.chdir(tmp_path)
    return CliRunner().invoke(run_cmd, list(args), obj={"dry_run": True})


def test_selection_ups_only_those_and_tears_nothing_down(tmp_path, monkeypatch):
    r = _invoke(tmp_path, monkeypatch, "--dev", "--no-hosts", "-d", "--core:backend", "--scraper:backend")
    assert r.exit_code == 0, r.output
    assert "only: backend scraper-backend" in r.output
    assert "-f compose/dev.yml up -d --build backend scraper-backend" in r.output
    assert " down" not in r.output
    assert "Logs: operationsdo run --development --core:backend --scraper:backend --skip-rebuild --logs" in r.output


def test_selection_down_removes_only_the_selection(tmp_path, monkeypatch):
    r = _invoke(tmp_path, monkeypatch, "--dev", "--down", "--core:worker")
    assert r.exit_code == 0, r.output
    assert "rm --stop --force backend-worker" in r.output
    assert " down" not in r.output


def test_passthrough_after_double_dash_reaches_up(tmp_path, monkeypatch):
    r = _invoke(tmp_path, monkeypatch, "--dev", "--no-hosts", "--skip-rebuild", "--", "--no-deps", "backend")
    assert r.exit_code == 0, r.output
    assert "up -d --no-deps backend" in r.output


def test_an_old_rc_without_run_alias_still_answers_to_dev(tmp_path, monkeypatch):
    """Backwards compatible: an rc written for ≤ 0.66 (no RUN_ALIAS) still runs with --dev, and is told how to say it."""
    r = _invoke(tmp_path, monkeypatch, "--dev", "--no-hosts", "-d", "--core:backend",
                rc=RC.replace("RUN_ALIAS = dev\n", ""))
    assert r.exit_code == 0, r.output
    assert "add `RUN_ALIAS = dev` to [development]" in r.output


def test_local_runs_the_local_section_by_its_own_name(tmp_path, monkeypatch):
    r = _invoke(tmp_path, monkeypatch, "--local", "--no-hosts", "-d", "--core:backend",
                rc=RC.replace("[development]\nRUN_ALIAS = dev\n", "[local]\n"))
    assert r.exit_code == 0, r.output
    assert "[local]" in r.output and "Logs: operationsdo run --local" in r.output
