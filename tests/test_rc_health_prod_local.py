"""rc health: [prod-local] (per-app layout spec) and the older [staging-local] both satisfy the check."""

from pathlib import Path

from operations.commands.rc_health import check_local

BASE = """[DEFAULT]
RC_VERSION=0.2
DEPLOYMENT=droplet
OPERATIONS_API_KEY=ops_x
OPERATIONS_CLIENT_ID=demo
[production]
DROPLET_IP=1.2.3.4
APP_DOMAIN=demo.example
[development]
DEPLOYMENT=none
COMPOSE_FILE=devops/demo/compose/dev.yml
[security]
"""


def _results(tmp_path: Path, extra: str) -> dict:
    rc_dir = tmp_path / "devops" / "operationsdo"
    rc_dir.mkdir(parents=True)
    rc = rc_dir / "demo.operationsdorc"
    rc.write_text(BASE + extra)
    rc.chmod(0o600)
    (rc_dir / "demo.operationsdorc.example").write_text(BASE + extra)
    checks, _ = check_local(rc, tmp_path)
    return {name: (level, detail) for level, name, detail in checks}


def _level(results: dict, name: str) -> str:
    return results[name][0]


def test_prod_local_is_accepted(tmp_path):
    r = _results(tmp_path, "[prod-local]\nINHERIT=production\nDEPLOYMENT=none\n")
    assert "[prod-local]" in r and _level(r, "[prod-local]") == _level(r, "[development]")


def test_staging_local_still_accepted(tmp_path):
    r = _results(tmp_path, "[staging-local]\nINHERIT=production\nDEPLOYMENT=none\n")
    assert "[staging-local]" in r and _level(r, "[staging-local]") == _level(r, "[development]")


def test_missing_names_both(tmp_path):
    r = _results(tmp_path, "")
    assert "[prod-local]" in r and "staging-local" in r["[prod-local]"][1]


def test_prod_local_without_inherit_warns(tmp_path):
    r = _results(tmp_path, "[prod-local]\nDEPLOYMENT=none\n")
    assert "[prod-local] INHERIT" in r
