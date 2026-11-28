"""`operationsdo crypto rotate-key` — the guards, and the order the unwind runs in.

The invariant every one of these defends:

    the ring is always a SUPERSET of the key versions present in the data.

Narrowing it while data is behind a key is the whole failure mode, so most of
what is asserted here is a REFUSAL, not a behaviour.
"""

import json

import click
import pytest

from operations.commands import crypto_app, crypto_rotate_key as rk

CONFIG = {
    "DROPLET_IP": "10.255.255.1",
    "DROPLET_USER": "root",
    "DEPLOY_PATH": "/opt/app",
    "CRYPTO_KEY_VAR": "FINSUITE_ENCRYPTION_KEYS",
    "FINSUITE_ENCRYPTION_KEYS": "v1:aaaa",
    "CRYPTO_TARGETS": "bf_backend:/code/scripts/crypto_keys.py",
}


def _report(primary="v1", ring=("v1",), versions=None, healthy=True, unreadable=()):
    return {
        "primary_version": primary,
        "versions_available": list(ring),
        "keyring_error": None,
        "warnings": [],
        "columns": [{"column": "t.c_encrypted", "purpose": "connector-credential",
                     "total": sum((versions or {"v1": 3}).values()),
                     "versions": dict(versions or {"v1": 3})}],
        "rotation": {"complete": True, "still_on_old_keys": [], "legacy_values": 0,
                     "legacy_by_column": {}, "retirable_versions": [],
                     "unreadable_versions": list(unreadable)},
        "unencrypted": {"values": 0, "by_column": {}},
        "healthy": healthy,
    }


# ── reconstructing the pre-rotation ring ─────────────────────────────────────
#
# The journal deliberately holds NO key material, so an unwind rebuilds the old
# ring by removing what this run added. That is what lets a rotation started on a
# laptop be unwound from anywhere.

def test_dropping_a_version_reconstructs_the_previous_ring():
    assert rk._drop_version("v2:NEW,v1:OLD", "v2") == "v1:OLD"
    assert rk._drop_version("v3:C,v2:B,v1:A", "v2") == "v3:C,v1:A"


def test_dropping_the_last_key_is_refused():
    """An empty ring is not a narrower ring, it is an outage."""
    with pytest.raises(click.ClickException, match="EMPTY keyring"):
        rk._drop_version("v1:ONLY", "v1")


def test_next_version_never_reissues_a_label():
    assert crypto_app.next_version("v1:a") == "v2"
    assert crypto_app.next_version("v3:c,v1:a") == "v4"


# ── the gate that no runbook can enforce ─────────────────────────────────────

def test_reencryption_is_refused_when_containers_kept_the_old_keyring():
    """A deploy can succeed while the containers keep the PREVIOUS ring. Then the
    re-encryption is a silent no-op that reports success — every downstream check
    stays green while nothing was rotated."""
    with pytest.raises(click.ClickException, match="NOT using the new key"):
        rk._assert_primary_is({"bf_backend": _report(primary="v1")}, "v2")


def test_reencryption_proceeds_once_every_container_is_on_the_new_key():
    rk._assert_primary_is({"bf_backend": _report(primary="v2")}, "v2")


def test_rows_on_counts_across_every_app_and_column():
    reports = {
        "bf": _report(versions={"v1": 2, "v2": 5}),
        "pr": _report(versions={"v1": 1}),
    }
    assert rk._rows_on(reports, "v1") == 3
    assert rk._rows_on(reports, "v2") == 5
    assert rk._rows_on(reports, "v9") == 0


# ── the rc must say where the keyring lives ──────────────────────────────────

def test_a_missing_key_var_says_exactly_what_to_add():
    with pytest.raises(click.ClickException, match="CRYPTO_KEY_VAR"):
        rk._key_var({"DROPLET_IP": "1.2.3.4"})


def test_every_listed_key_var_is_widened_together(tmp_path, monkeypatch):
    """A monorepo carries the ring once per app (suffixed) beside the bare one: one
    rotation must widen ALL of them, or an app silently stays on the old key."""
    rc = tmp_path / "app.operationsdorc"
    rc.write_text("[production]\nFINSUITE_ENCRYPTION_KEYS=v1:OLD\n"
                  "FINSUITE_ENCRYPTION_KEYS_INVOICEAPP=v1:OLD\n"
                  "FINSUITE_ENCRYPTION_KEYS_BUDGETAPP=v1:OLD\n")
    key_var = "FINSUITE_ENCRYPTION_KEYS,FINSUITE_ENCRYPTION_KEYS_INVOICEAPP FINSUITE_ENCRYPTION_KEYS_BUDGETAPP"
    assert rk._key_vars(key_var) == ["FINSUITE_ENCRYPTION_KEYS", "FINSUITE_ENCRYPTION_KEYS_INVOICEAPP", "FINSUITE_ENCRYPTION_KEYS_BUDGETAPP"]
    monkeypatch.setattr("operations.config.load_config",
                        lambda p, t="production": {n: "v1:OLD" for n in rk._key_vars(key_var)})
    journal = {"to_version": "v2"}
    rk._phase_rc_edit(_ctx(), journal, rc, "production", key_var, "v2:NEW")
    text = rc.read_text()
    for name in rk._key_vars(key_var):
        assert f"{name}=v2:NEW,v1:OLD" in text, text
    assert "bak." in journal["rc_backup"]


def test_drifted_per_app_copies_are_refused_before_rotating():
    with pytest.raises(click.ClickException, match="same keyring"):
        rk._ring_of({"FINSUITE_ENCRYPTION_KEYS": "v1:A", "FINSUITE_ENCRYPTION_KEYS_INVOICEAPP": "v1:B"},
                    "FINSUITE_ENCRYPTION_KEYS,FINSUITE_ENCRYPTION_KEYS_INVOICEAPP")


def test_an_empty_ring_is_refused():
    with pytest.raises(click.ClickException, match="empty or missing"):
        rk._ring_of({"K": "  "}, "K")


# ── fingerprints, not keys ───────────────────────────────────────────────────

def test_fingerprints_identify_a_key_without_revealing_it():
    key = "some-secret-key-material"
    fp = rk._fingerprint(key)
    assert len(fp) == 10 and key not in fp
    assert rk._fingerprint(key) == fp
    assert rk._fingerprint("other") != fp


def test_generated_keys_are_32_bytes_and_unique():
    import base64
    a, b = rk.generate_key(), rk.generate_key()
    assert a != b
    assert len(base64.urlsafe_b64decode(a + "==")) == 32


# ── the unwind: DATA FIRST, then config ──────────────────────────────────────
#
# Narrowing the ring before the rows have come off the new key is the one way to
# make a database unreadable. These assert the ORDER, not just the actions.

class RecordingSSH:
    """Records every command, and lets the audit answer CHANGE after a deploy —
    which is the whole point of the deploy, so a fake that ignores it would prove
    nothing."""

    def __init__(self, results, audit_after_deploy=None, order=None):
        self.results = results
        self.audit_after_deploy = audit_after_deploy
        self.deployed = False
        self.commands = []
        self.order = order if order is not None else []

    def run(self, cmd, stream=False):
        self.commands.append(cmd)
        if "--to-version" in cmd:
            # into the SAME sequence as the config steps, so "data first" is a
            # real ordering assertion rather than two unrelated observations
            self.order.append("move_data")
        if "audit" in cmd and self.deployed and self.audit_after_deploy is not None:
            return 0, json.dumps(self.audit_after_deploy), ""
        for key, payload in self.results.items():
            if key in cmd:
                return 0, json.dumps(payload), ""
        if "__NO_JOURNAL__" in cmd or "-f " in cmd:
            return 0, "__NO_JOURNAL__", ""
        return 0, "__JOURNAL_WRITTEN__", ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.fixture
def unwind_env(monkeypatch, tmp_path):
    """Wire the unwind to fakes and record the order of every side effect."""
    order = []
    rc = tmp_path / "app.operationsdorc"
    rc.write_text("[production]\nFINSUITE_ENCRYPTION_KEYS=v2:NEW,v1:OLD\n")

    monkeypatch.setattr("operations.cli._require_config", lambda c: CONFIG)
    monkeypatch.setattr("operations.config.load_config",
                        lambda p, t="production": {**CONFIG,
                                                   "FINSUITE_ENCRYPTION_KEYS": "v2:NEW,v1:OLD"})
    monkeypatch.setattr("operations.commands.rotate_env.upload_rc_and_verify",
                        lambda *a, **k: order.append("ci_upload"))
    holder = {}

    def _deploy(*a, **k):
        order.append("deploy")
        if holder.get("ssh") is not None:
            holder["ssh"].deployed = True     # the ring on the containers changed
    monkeypatch.setattr(rk, "_phase_deploy", _deploy)
    return order, rc, holder


def _ctx():
    context = click.Context(click.Command("rotate-key"))
    context.obj = {"config": CONFIG, "dry_run": False, "verbose": False,
                   "target": "production", "config_path": None}
    return context


def test_unwind_moves_data_back_before_touching_the_ring(unwind_env, monkeypatch):
    order, rc, holder = unwind_env
    ssh = RecordingSSH(
        {"--to-version v1": {"ok": True, "moved_count": 4},
         "audit": _report(primary="v2", ring=("v2", "v1"), versions={"v1": 4})},
        # after the redeploy the containers are back on the OLD key
        audit_after_deploy=_report(primary="v1", ring=("v1",), versions={"v1": 4}),
        order=order,
    )
    holder["ssh"] = ssh
    monkeypatch.setattr("operations.cli._open_ssh", lambda *a, **k: ssh)

    journal = {"state": rk.REENCRYPTED, "from_version": "v1", "to_version": "v2"}
    rk.unwind(_ctx(), journal, rc, "production", "FINSUITE_ENCRYPTION_KEYS")

    backwards = [c for c in ssh.commands if "--to-version v1" in c]
    assert backwards, "the unwind must move values back off the new key"
    assert "--i-am-moving-backwards" in backwards[0], "must be explicit about direction"
    # THE assertion: every data move precedes every config change.
    assert order == ["move_data", "ci_upload", "deploy"], order


def test_unwind_stops_wide_when_values_cannot_be_moved_back(unwind_env, monkeypatch):
    """The safe resting place is the WIDE ring. An unwind that cannot finish must
    stop, NOT press on to narrow — a stalled rotation with both keys live is a
    tidy-up; a narrow ring with data behind the missing key is an incident."""
    order, rc, holder = unwind_env
    ssh = RecordingSSH({"--to-version v1": {"ok": False, "error": "no key for v2",
                                            "moved_count": 0, "failed": []}})
    monkeypatch.setattr("operations.cli._open_ssh", lambda *a, **k: ssh)

    journal = {"state": rk.REENCRYPTED, "from_version": "v1", "to_version": "v2"}
    with pytest.raises(click.ClickException, match="BOTH KEYS ARE STILL ON THE RING"):
        rk.unwind(_ctx(), journal, rc, "production", "FINSUITE_ENCRYPTION_KEYS")

    assert "ci_upload" not in order, "must not narrow the ring after failing to move data"
    assert "deploy" not in order
    assert journal["unwind_failed"] is True


def test_unwind_stops_wide_when_rows_remain_on_the_new_key(unwind_env, monkeypatch):
    """A backwards rotate that reports ok but leaves stragglers must not narrow."""
    order, rc, holder = unwind_env
    ssh = RecordingSSH({"--to-version v1": {"ok": True, "moved_count": 1},
                        "audit": _report(primary="v2", ring=("v2", "v1"),
                                         versions={"v1": 3, "v2": 2})})
    monkeypatch.setattr("operations.cli._open_ssh", lambda *a, **k: ssh)

    journal = {"state": rk.VERIFIED, "from_version": "v1", "to_version": "v2"}
    with pytest.raises(click.ClickException, match="still on v2"):
        rk.unwind(_ctx(), journal, rc, "production", "FINSUITE_ENCRYPTION_KEYS")
    assert "ci_upload" not in order


def test_an_early_failure_unwinds_config_only(unwind_env, monkeypatch):
    """Nothing was re-encrypted yet, so there is no data step to run — and no
    backwards rotate should be issued."""
    order, rc, holder = unwind_env
    ssh = RecordingSSH({"audit": _report(primary="v1", ring=("v1",))})
    monkeypatch.setattr("operations.cli._open_ssh", lambda *a, **k: ssh)

    journal = {"state": rk.CI_UPLOADED, "from_version": "v1", "to_version": "v2"}
    rk.unwind(_ctx(), journal, rc, "production", "FINSUITE_ENCRYPTION_KEYS")

    assert not [c for c in ssh.commands if "--to-version" in c]
    assert "ci_upload" in order
    assert "deploy" not in order, "nothing was deployed, so nothing to redeploy"


# ── the journal must never hold key material ─────────────────────────────────

def test_the_journal_never_contains_key_material():
    """The journal is written to the droplet. A key in it defeats the encryption
    it is protecting — a stolen disk yields both the ciphertext and the key.

    This caught a real bug: the key was assigned into the journal dict and popped
    again AFTER the write, so it reached /opt/finsuite/.ops-key-rotation.json.
    """
    import operations.commands.crypto_app as ca

    written = []

    class CapturingSSH:
        def run(self, cmd, stream=False):
            if "cat >" in cmd:
                written.append(cmd)
            return 0, "__JOURNAL_WRITTEN__", ""

    secret = "SUPERSECRETKEYMATERIAL1234567890abcdefgh="
    journal = {"run_id": "x", "from_version": "v1", "to_version": "v2",
               "fingerprints": {"v2": rk._fingerprint(f"v2:{secret}")},
               "state": rk.ESCROWED, "history": []}
    ca.write_journal(CapturingSSH(), {"DEPLOY_PATH": "/opt/app"}, journal)

    assert written, "nothing was written"
    body = "\n".join(written)
    assert secret not in body, "KEY MATERIAL reached the journal"
    assert rk._fingerprint(f"v2:{secret}") in body, "the fingerprint should be kept"


def test_fingerprint_cannot_reconstruct_the_key():
    secret = "another-secret-key"
    assert secret not in rk._fingerprint(secret)
    assert len(rk._fingerprint(secret)) == 10
