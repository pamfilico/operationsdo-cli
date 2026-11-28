"""`operationsdo crypto audit` / `crypto rotate` for a non-operations.do repo.

These cover the parts that are easy to get quietly wrong: parsing the rc,
surviving application noise on stdout, and refusing to rotate when a key is
missing from the ring.
"""

import json

import click
import pytest

from operations.commands import crypto_app

CONFIG = {
    "DROPLET_IP": "10.255.255.1",
    "DROPLET_USER": "root",
    "CRYPTO_TARGETS": (
        "budgetapp_backend:/code/scripts/crypto_keys.py "
        "invoiceapp_backend:/app/scripts/crypto_keys.py"
    ),
}

HEALTHY = {
    "primary_version": "v2",
    "versions_available": ["v2", "v1"],
    "keyring_error": None,
    "warnings": [],
    "columns": [{"column": "connector_credentials.subscription_key_encrypted",
                 "purpose": "connector-credential", "total": 3, "versions": {"v2": 3}}],
    "rotation": {"complete": True, "still_on_old_keys": [], "legacy_values": 0,
                 "legacy_by_column": {}, "retirable_versions": ["v1"],
                 "unreadable_versions": []},
    "unencrypted": {"values": 0, "by_column": {}},
    "healthy": True,
}


def _report(**overrides):
    report = json.loads(json.dumps(HEALTHY))
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(report.get(key), dict):
            report[key].update(value)
        else:
            report[key] = value
    return report


class FakeSSH:
    """Returns a queued JSON document per `docker exec`, and records commands."""

    def __init__(self, responses, noise=""):
        self.responses = dict(responses)
        self.noise = noise
        self.commands = []

    def run(self, cmd, stream=False):
        self.commands.append(cmd)
        for key, payload in self.responses.items():
            if key in cmd:
                return 0, self.noise + json.dumps(payload), ""
        return 1, "", f"no stub for {cmd}"

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def ctx():
    context = click.Context(click.Command("crypto"))
    context.obj = {"config": CONFIG, "dry_run": False, "verbose": False,
                   "target": "production"}
    return context


@pytest.fixture
def patched(monkeypatch):
    """Swap the SSH factory and the config lookup for the fake."""
    holder = {}

    def install(ssh):
        holder["ssh"] = ssh
        monkeypatch.setattr("operations.cli._open_ssh", lambda *a, **k: ssh)
        monkeypatch.setattr("operations.cli._require_config", lambda c: CONFIG)
        return ssh

    return install


# ── rc parsing ───────────────────────────────────────────────────────────────

def test_targets_parse_whitespace_and_comma_separated():
    assert crypto_app.targets_from_config(CONFIG) == [
        ("budgetapp_backend", "/code/scripts/crypto_keys.py"),
        ("invoiceapp_backend", "/app/scripts/crypto_keys.py"),
    ]
    assert crypto_app.targets_from_config({"CRYPTO_TARGETS": "a:/x.py,b:/y.py"}) == [
        ("a", "/x.py"), ("b", "/y.py")]


def test_a_target_without_a_script_gets_the_default():
    assert crypto_app.targets_from_config({"CRYPTO_TARGETS": "web"}) == [
        ("web", crypto_app.DEFAULT_SCRIPT)]


def test_no_targets_is_empty_not_an_error():
    """Emptiness is what makes `operationsdo crypto audit` fall through to the
    operations.do API path instead of hijacking it."""
    assert crypto_app.targets_from_config({}) == []


# ── output parsing ───────────────────────────────────────────────────────────

def test_json_is_found_despite_application_noise_on_stdout():
    """Several of these apps print at import ('APP_NAME:  None'), so the payload
    is not the whole stream. json.loads(output) would fail on every real run."""
    parsed = crypto_app._extract_json('APP_NAME:  None\nloaded 3 blueprints\n{"a": 1}\n')
    assert parsed == {"a": 1}


def test_trailing_output_after_the_json_is_ignored():
    assert crypto_app._extract_json('{"a": 1}\nteardown complete\n') == {"a": 1}


def test_output_with_no_json_is_a_clear_error(ctx, patched):
    patched(FakeSSH({}))
    with pytest.raises(click.ClickException, match="could not read a result"):
        crypto_app.audit(ctx, verify=False, as_json=False)


# ── audit ────────────────────────────────────────────────────────────────────

def test_audit_queries_every_target(ctx, patched):
    ssh = patched(FakeSSH({"budgetapp_backend": HEALTHY,
                           "invoiceapp_backend": HEALTHY}))
    crypto_app.audit(ctx, verify=False, as_json=False)
    assert any("budgetapp_backend" in c and "/code/scripts/crypto_keys.py" in c
               for c in ssh.commands)
    assert any("invoiceapp_backend" in c and "/app/scripts/crypto_keys.py" in c
               for c in ssh.commands)
    assert all("--json" in c for c in ssh.commands)


def test_audit_survives_noise_from_a_real_app(ctx, patched):
    patched(FakeSSH({"backend": HEALTHY}, noise="APP_NAME:  None\n"))
    ctx.obj["config"] = {**CONFIG, "CRYPTO_TARGETS": "backend:/code/s.py"}
    crypto_app.audit(ctx, verify=False, as_json=False)


def test_audit_exits_nonzero_when_a_value_is_unreadable(ctx, patched):
    sick = _report(rotation={"unreadable_versions": ["v1"]}, healthy=False)
    patched(FakeSSH({"budgetapp_backend": sick, "invoiceapp_backend": HEALTHY}))
    with pytest.raises(SystemExit) as exit_info:
        crypto_app.audit(ctx, verify=False, as_json=False)
    assert exit_info.value.code == 1


def test_audit_passes_verify_through(ctx, patched):
    ssh = patched(FakeSSH({"budgetapp_backend": HEALTHY,
                           "invoiceapp_backend": HEALTHY}))
    crypto_app.audit(ctx, verify=True, as_json=False)
    assert all("audit --verify" in c for c in ssh.commands)


# ── rotate ───────────────────────────────────────────────────────────────────

def test_rotate_refuses_when_a_key_is_missing_from_the_ring(ctx, patched):
    """The one unrecoverable mistake. Rotating now strands those rows on a key
    nobody has, so this must stop BEFORE any write."""
    sick = _report(rotation={"unreadable_versions": ["v1"]}, healthy=False)
    ssh = patched(FakeSSH({"budgetapp_backend": sick, "invoiceapp_backend": HEALTHY}))
    with pytest.raises(click.ClickException, match="cannot read"):
        crypto_app.rotate(ctx, apply=True, as_json=False, yes=True)
    assert not any("rotate" in c for c in ssh.commands), "must not write after refusing"


def test_rotate_dry_run_does_not_pass_apply(ctx, patched):
    moved = {"dry_run": True, "primary": "v2", "moved": [], "moved_count": 2,
             "already_current": 0, "failed": [], "ok": True}
    ssh = patched(FakeSSH({"budgetapp_backend": HEALTHY,
                           "invoiceapp_backend": HEALTHY}))
    ssh.responses = {"audit": HEALTHY, "rotate": moved}
    crypto_app.rotate(ctx, apply=False, as_json=False, yes=True)
    rotate_commands = [c for c in ssh.commands if " rotate" in c]
    assert rotate_commands and all("--apply" not in c for c in rotate_commands)


def test_rotate_reports_failures_and_exits_nonzero(ctx, patched):
    bad = {"dry_run": False, "primary": "v2", "moved": [], "moved_count": 0,
           "already_current": 0,
           "failed": [{"value": "connector_credentials.x#1", "error": "no key"}],
           "ok": False}
    ssh = patched(FakeSSH({}))
    ssh.responses = {"audit": HEALTHY, "rotate": bad}
    with pytest.raises(SystemExit) as exit_info:
        crypto_app.rotate(ctx, apply=True, as_json=False, yes=True)
    assert exit_info.value.code == 1


def test_rotate_without_targets_says_what_to_add(ctx, patched, monkeypatch):
    monkeypatch.setattr("operations.cli._require_config", lambda c: {"DROPLET_IP": "1.2.3.4"})
    monkeypatch.setattr("operations.cli._open_ssh", lambda *a, **k: FakeSSH({}))
    with pytest.raises(click.ClickException, match="CRYPTO_TARGETS"):
        crypto_app.rotate(ctx, apply=False, as_json=False, yes=True)


# ── retiring a key ───────────────────────────────────────────────────────────
#
# The only genuinely dangerous move, and until now completely ungated.

def _with_versions(**versions):
    return _report(columns=[{"column": "connector_credentials.subscription_key_encrypted",
                             "purpose": "connector-credential",
                             "total": sum(versions.values()),
                             "versions": versions}])


def test_retire_refuses_while_live_values_are_still_on_the_key(ctx, patched):
    patched(FakeSSH({"budgetapp_backend": _with_versions(v1=3, v2=9),
                     "invoiceapp_backend": _with_versions(v2=5)}))
    with pytest.raises(click.ClickException, match="NOT safe to retire"):
        crypto_app.retire_key(ctx, version="v1", backups_root="does-not-exist",
                              ignore_backups=False, yes=True)


def test_retire_refuses_to_drop_the_primary(ctx, patched):
    patched(FakeSSH({"budgetapp_backend": _with_versions(v2=4),
                     "invoiceapp_backend": _with_versions(v2=4)}))
    with pytest.raises(click.ClickException, match="NOT safe to retire"):
        crypto_app.retire_key(ctx, version="v2", backups_root="does-not-exist",
                              ignore_backups=False, yes=True)


def test_retire_allows_a_version_nothing_is_standing_on(ctx, patched):
    patched(FakeSSH({"budgetapp_backend": _with_versions(v2=9),
                     "invoiceapp_backend": _with_versions(v2=5)}))
    crypto_app.retire_key(ctx, version="v1", backups_root="does-not-exist",
                          ignore_backups=False, yes=True)


def test_retire_refuses_when_a_retained_backup_still_needs_the_key(ctx, patched, tmp_path):
    """The one that bites on a weekly rotation: the live database moved on within
    minutes, last month's dump did not."""
    run = tmp_path / "cluster" / "db" / "2026-08-01T00-00-00Z"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({
        "started_at": "2026-08-01T00:00:00Z",
        "encryption": {"scanned": True, "key_versions": {"v1": 12}},
    }))
    patched(FakeSSH({"budgetapp_backend": _with_versions(v2=9),
                     "invoiceapp_backend": _with_versions(v2=5)}))
    with pytest.raises(click.ClickException, match="NOT safe to retire"):
        crypto_app.retire_key(ctx, version="v1", backups_root=str(tmp_path),
                              ignore_backups=False, yes=True)


def test_a_backup_with_no_key_record_blocks_rather_than_being_assumed_safe(
    ctx, patched, tmp_path
):
    """"We did not look" and "there is nothing there" must not be the same answer
    to "may I destroy this key"."""
    run = tmp_path / "cluster" / "db" / "2026-08-01T00-00-00Z"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({"started_at": "2026-08-01T00:00:00Z"}))
    patched(FakeSSH({"budgetapp_backend": _with_versions(v2=9),
                     "invoiceapp_backend": _with_versions(v2=5)}))
    with pytest.raises(click.ClickException, match="NOT safe to retire"):
        crypto_app.retire_key(ctx, version="v1", backups_root=str(tmp_path),
                              ignore_backups=False, yes=True)


def test_ignore_backups_is_the_deliberate_override(ctx, patched, tmp_path):
    run = tmp_path / "cluster" / "db" / "2026-08-01T00-00-00Z"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({
        "started_at": "2026-08-01T00:00:00Z",
        "encryption": {"scanned": True, "key_versions": {"v1": 12}},
    }))
    patched(FakeSSH({"budgetapp_backend": _with_versions(v2=9),
                     "invoiceapp_backend": _with_versions(v2=5)}))
    crypto_app.retire_key(ctx, version="v1", backups_root=str(tmp_path),
                          ignore_backups=True, yes=True)
