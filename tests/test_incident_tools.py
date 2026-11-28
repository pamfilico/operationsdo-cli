"""Tests for the 2026-08-16 incident tooling: rotate-env, rotate-key, mask-vars, block-ip,
schedule-security, scan --forensics. Offline (fake conn / fake API) + dry-run CLI smoke."""

from pathlib import Path

from click.testing import CliRunner

from operations.cli import cli
from operations.commands.rotate_env import replace_keys_in_rc
from operations.commands.mask_vars import is_maskable, _scopes_from_repo_url, mask_scope
from operations.commands.block_ip import rules_for
from operations.commands import mask_vars as mv
from operations.commands import scan as sc

RC = """[DEFAULT]
ROOT_DOMAIN=example.com
GITLAB_REPO_URL=https://gitlab.com/pamfilico/adsapp-suite/adsapp_monorepo.git
GITLAB_TOKEN=glpat-xxxx.xxxx.xxxx.xxxx

[production]
DROPLET_IP=10.255.255.1
DROPLET_USER=root
DROPLET_PASSWORD=pw
DEPLOY_PATH=/opt/app
NEXTAUTH_SECRET_CORE=old-secret
EMAIL_SERVER_PASSWORD_CORE=old-pw
EMAIL_SERVER_PASSWORD_CRAWLERAPP=old-pw

[security]
[[ufw]]
enabled = true
"""


def _rc(tmp_path):
    p = tmp_path / "suite.operationsdorc"
    p.write_text(RC)
    return p


# ── rotate-env ──
def test_replace_keys_anywhere_and_insert_missing(tmp_path):
    p = _rc(tmp_path)
    out = replace_keys_in_rc(p, "production", {"EMAIL_SERVER_PASSWORD_CORE": "NEW", "EMAIL_SERVER_PASSWORD_CRAWLERAPP": "NEW",
                                               "GITLAB_TOKEN": "glpat-new", "REDIS_PASSWORD_CORE": "r"})
    s = p.read_text()
    assert out == {"EMAIL_SERVER_PASSWORD_CORE": "replaced", "EMAIL_SERVER_PASSWORD_CRAWLERAPP": "replaced",
                   "GITLAB_TOKEN": "replaced", "REDIS_PASSWORD_CORE": "inserted"}
    assert "EMAIL_SERVER_PASSWORD_CORE=NEW\n" in s and "EMAIL_SERVER_PASSWORD_CRAWLERAPP=NEW\n" in s
    assert "GITLAB_TOKEN=glpat-new" in s                       # [DEFAULT] key replaced in place
    assert s.index("[production]\nREDIS_PASSWORD_CORE=r") > 0    # inserted right under the target header
    assert "[[ufw]]\nenabled = true" in s                        # nested blocks untouched
    assert "old-pw" not in s and "NEXTAUTH_SECRET_CORE=old-secret" in s  # untouched keys stay


def test_rotate_env_dry_run_never_prints_value(tmp_path):
    p = _rc(tmp_path)
    res = CliRunner().invoke(cli, ["-c", str(p), "-t", "production", "--dry-run", "rotate-env",
                                   "NEXTAUTH_SECRET_CORE", "SUPERSECRETVALUE", "--also", "EMAIL_SERVER_PASSWORD_CORE"])
    assert res.exit_code == 0, res.output
    assert "SUPERSECRETVALUE" not in res.output
    assert "NEXTAUTH_SECRET_CORE, EMAIL_SERVER_PASSWORD_CORE" in res.output
    assert p.read_text() == RC  # dry-run touches nothing


def test_rotate_env_requires_value_or_generate(tmp_path):
    p = _rc(tmp_path)
    res = CliRunner().invoke(cli, ["-c", str(p), "-t", "production", "--dry-run", "rotate-env", "X"])
    assert res.exit_code != 0 and "--generate" in res.output


# ── mask-vars ──
def test_maskable_rules():
    assert is_maskable("glpat-" + "Ab1" * 7)
    assert is_maskable("dop_v1_" + "a" * 64)
    assert not is_maskable("short")
    assert not is_maskable("has space value")
    assert not is_maskable("multi\nline")
    assert not is_maskable("owner@example.com!")   # '!' not allowed


def test_scopes_from_repo_url():
    assert _scopes_from_repo_url("https://gitlab.com/pamfilico/adsapp-suite/adsapp_monorepo.git") == ["pamfilico", "pamfilico/adsapp-suite"]
    assert _scopes_from_repo_url("git@gitlab.com:a/b.git") == ["a"]


def test_mask_scope_masks_only_maskable_env_vars(monkeypatch):
    calls = []
    def fake_api(method, url, token, data=None):
        if method == "GET":
            return 200, [
                {"key": "TOK", "value": "glpat-abcd.efgh.ijkl.mnop", "variable_type": "env_var", "masked": False, "protected": False},
                {"key": "MAIL", "value": "me@x.y", "variable_type": "env_var", "masked": False, "protected": False},
                {"key": "RC", "value": "[production]\nX=1", "variable_type": "file", "masked": False, "protected": True},
                {"key": "DONE", "value": "already-masked-value", "variable_type": "env_var", "masked": True, "protected": False},
            ]
        calls.append((method, url, data)); return 200, {}
    monkeypatch.setattr(mv, "_api_request", fake_api)
    r = mask_scope("t", "groups", "pamfilico", protect=False, dry_run=False)
    assert r["masked"] == 1 and r["already"] == 1 and r["not_maskable"] == ["MAIL"] and r["file"] == ["RC"]
    assert calls == [("PUT", f"{mv.GITLAB_API}/groups/pamfilico/variables/TOK", {"masked": True})]


# ── block-ip ──
def test_block_rules_are_idempotent_checks():
    r = rules_for("198.51.100.47")
    assert len(r) == 3 and all("iptables -C" in x and "|| iptables -I" in x for x in r)
    assert any("DOCKER-USER -d 198.51.100.47" in x for x in r) and any("DOCKER-USER -s 198.51.100.47" in x for x in r) and any("OUTPUT -d 198.51.100.47" in x for x in r)
    u = rules_for("198.51.100.47", unblock=True)
    assert len(u) == 1 and "iptables -D DOCKER-USER -d 198.51.100.47" in u[0]


def test_block_ip_cli_validates_ip_and_dry_runs(tmp_path):
    p = _rc(tmp_path)
    bad = CliRunner().invoke(cli, ["-c", str(p), "-t", "production", "--dry-run", "block-ip", "not.an.ip"])
    assert bad.exit_code != 0
    ok = CliRunner().invoke(cli, ["-c", str(p), "-t", "production", "--dry-run", "block-ip", "1.2.3.4", "--persist"])
    assert ok.exit_code == 0, ok.output
    assert "DOCKER-USER -d 1.2.3.4" in ok.output and "ops-blocklist.service" in ok.output


# ── schedule-security ──
def test_schedule_security_dry_run(tmp_path):
    p = _rc(tmp_path)
    import operations.commands.schedule_security as ss
    res = CliRunner().invoke(cli, ["-c", str(p), "-t", "production", "--dry-run", "schedule-security"], catch_exceptions=False) if False else None
    # offline: stub the list call
    orig = ss._api_request
    ss._api_request = lambda m, u, t, d=None: (200, [])
    try:
        res = CliRunner().invoke(cli, ["-c", str(p), "-t", "production", "--dry-run", "schedule-security", "--cron", "0 3 * * *"])
    finally:
        ss._api_request = orig
    assert res.exit_code == 0, res.output
    assert "SECURITY_SCAN=1" in res.output and "0 3 * * *" in res.output


# ── scan --forensics ──
def test_scan_forensics_cmd_covers_flagged_pids_and_containers():
    class Conn:
        def __init__(self): self.cmds = []
        def run(self, cmd, stream=True):
            self.cmds.append(cmd); return 0, "/root/forensics-lbl.tgz\n", ""
    conn = Conn()
    res = {"procs": [{"pid": 11, "container": "adsapp_frontend"}], "conns": [{"pid": 22, "container": "adsapp_testclientnextjs"}]}
    remote = sc.capture_forensics(conn, res, "lbl", local_dir=None)
    assert remote == "/root/forensics-lbl.tgz"
    cmd = conn.cmds[0]
    assert "for p in 11 22;" in cmd and "adsapp_frontend adsapp_testclientnextjs" in cmd
    assert "/proc/$p/exe" in cmd and "docker logs --since 72h" in cmd and "nsenter -t $p -n ss" in cmd


def test_scan_cli_has_forensics_flags(tmp_path):
    p = _rc(tmp_path)
    res = CliRunner().invoke(cli, ["-c", str(p), "-t", "production", "--dry-run", "scan", "--forensics", "--kill", "procs"])
    assert res.exit_code == 0, res.output


# ── fleet ──
def test_fleet_discovers_and_skips_placeholders(tmp_path):
    from operations.commands.fleet import discover, _load
    (tmp_path / "a").mkdir(); (tmp_path / "b").mkdir(); (tmp_path / "node_modules").mkdir()
    (tmp_path / "a" / "x.operationsdorc").write_text("[production]\nDROPLET_IP=10.0.0.1\nDROPLET_USER=root\nROOT_DOMAIN=x.io\n")
    (tmp_path / "b" / "y.operationsdorc").write_text("[production]\nDROPLET_IP=CHANGE_ME\n")
    (tmp_path / "b" / "y.operationsdorc.example").write_text("[production]\nDROPLET_IP=1.1.1.1\n")
    (tmp_path / "b" / "y.operationsdorc.bak.1").write_text("[production]\nDROPLET_IP=1.1.1.1\n")
    (tmp_path / "node_modules" / "z.operationsdorc").write_text("[production]\nDROPLET_IP=2.2.2.2\n")
    found = discover(tmp_path)
    assert [f.name for f in found] == ["x.operationsdorc", "y.operationsdorc"]
    assert _load(found[0], "production")["ROOT_DOMAIN"] == "x.io"
    assert _load(found[1], "production") is None


def test_fleet_cli_dry_run(tmp_path):
    (tmp_path / "x.operationsdorc").write_text("[production]\nDROPLET_IP=10.0.0.1\nDROPLET_USER=root\nROOT_DOMAIN=x.io\n")
    res = CliRunner().invoke(cli, ["--dry-run", "fleet", "--dir", str(tmp_path), "--local-only"])
    assert res.exit_code == 0, res.output
    assert "x.io" in res.output and "checking 1" in res.output


def test_rotate_env_flags_default_to_full_pipeline(tmp_path, monkeypatch):
    """Regression: --no-upload/--no-deploy/--no-verify must default to False (full pipeline runs)."""
    from operations.commands import rotate_env as re_
    seen = {}
    monkeypatch.setattr(re_, "run", lambda ctx, key, value, generate, also, upload, do_deploy, do_verify: seen.update(
        upload=upload, do_deploy=do_deploy, do_verify=do_verify))
    p = _rc(tmp_path)
    res = CliRunner().invoke(cli, ["-c", str(p), "-t", "production", "rotate-env", "K", "V"])
    assert res.exit_code == 0, res.output
    assert seen == {"upload": True, "do_deploy": True, "do_verify": True}
    CliRunner().invoke(cli, ["-c", str(p), "-t", "production", "rotate-env", "K", "V", "--no-upload"])
    assert seen["upload"] is False


# ── upload-env frontend filter ──
def test_frontend_env_allowlist_and_deny():
    from operations.commands.upload_env import frontend_env
    env = "\n".join([
        "NEXT_PUBLIC_API_URL=https://x", "NEXTAUTH_SECRET=s", "NEXTAUTH_URL=u", "EMAIL_SERVER_PASSWORD=p",
        "BACKEND_URL=http://backend:5000", "DROPLET_SSH_KEY_B64=AAA", "SQLALCHEMY_DATABASE_URI=postgres://",
        "REDIS_URL=redis://", "GITLAB_TOKEN=glpat", "SPACES_SECRET_KEY=k", "SECRET_KEY=x", "ADMIN_PASSWORD=a",
        "GOOGLE_CLIENT_SECRET=g", "MAGIC_LINK_ENABLED=1", "STORAGE_SECRET_KEY=z", "MYAPP_FLAG=1", "# comment",
    ])
    out, kept, dropped = frontend_env(env, {})
    assert set(kept) == {"NEXT_PUBLIC_API_URL", "NEXTAUTH_SECRET", "NEXTAUTH_URL", "EMAIL_SERVER_PASSWORD",
                         "BACKEND_URL", "GOOGLE_CLIENT_SECRET", "MAGIC_LINK_ENABLED"}
    assert "DROPLET_SSH_KEY_B64" in dropped and "SQLALCHEMY_DATABASE_URI" in dropped and "MYAPP_FLAG" in dropped
    assert "DROPLET" not in out and "postgres" not in out
    # extra allow via rc, deny still wins
    out2, kept2, _ = frontend_env(env, {"FRONTEND_ENV_ALLOW_EXTRA": r"^(MYAPP_.*|DROPLET_SSH_KEY_B64)$"})
    assert "MYAPP_FLAG" in kept2 and "DROPLET_SSH_KEY_B64" not in kept2
