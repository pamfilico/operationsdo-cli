"""The rotation engine against fakes: every step, the ledger, the journal, resume, and the refusals."""

import hashlib
import json
from contextlib import contextmanager
from pathlib import Path

import click
import pytest

from operations.secrets import engine
from operations.secrets.sections import RotationError, load_sections, section_values

RC = """[production]
OPERATIONS_CLIENT_ID=00000000-0000-0000-0000-00000000c1d0
DROPLET_IP=192.0.2.10
FRONTEND_URL=https://app.example.com
NEXTAUTH_SECRET=old-secret
SMTP_USER=myapp-prod
SMTP_PASSWORD=old-pass
EMAIL_SERVER_USER=myapp-prod
EMAIL_SERVER_PASSWORD=old-pass

[rotation:base64url32]
keys  = NEXTAUTH_SECRET
check = http:/api/auth/session=200, nolog:JWEDecryptionFailed

[rotation:smtp2go]
keys = SMTP_PASSWORD, EMAIL_SERVER_PASSWORD
"""
CID = "00000000-0000-0000-0000-00000000c1d0"
NEW_SMTP = "S" * 43


def fp(v):
    return hashlib.sha256(v.encode()).hexdigest()[:10]


class World:
    """operations.do + GitLab + the droplet, faked together so they stay consistent."""

    def __init__(self, rc_path):
        self.rc_path = rc_path
        self.stored = rc_path.read_text()
        self.gitlab = None
        self.ledger = []          # (status, fields)
        self.containers = {}      # name -> env
        self.fail_deploy = 0
        self.lose_rotate_answer = False
        self.http = 200
        self.log_hits = 0
        self.calls = []

    # operations.do
    def get(self, path, params=None, **kw):
        self.calls.append(("GET", path))
        if path == "/smtp2go/keys":
            return [{"id": "k1", "is_active": True}]
        if path == "/smtp2go/keys/k1":
            return {"accounts": [{"kind": "subaccount", "external_id": "sub1",
                                  "smtp_users": [{"username": "myapp-prod"}]}]}
        raise AssertionError(path)

    def post(self, path, body=None, **kw):
        self.calls.append(("POST", path))
        if path == f"/user/clients/{CID}/rc":
            return {"rc_text": self.stored}
        if path == f"/user/clients/{CID}/sync":
            self.stored = body["rc_text"]
            return {}
        if path == f"/clients/{CID}/rotations":
            self.ledger.append(("started", body))
            return {"id": "rot-1"}
        if path == "/smtp2go/keys/k1/smtp-users/myapp-prod/rotate-password":
            assert body["subaccount_id"] == "sub1" and body["password_keys"] == ["SMTP_PASSWORD", "EMAIL_SERVER_PASSWORD"]
            text = self.stored.replace("SMTP_PASSWORD=old-pass", f"SMTP_PASSWORD={NEW_SMTP}")
            self.stored = text.replace("EMAIL_SERVER_PASSWORD=old-pass", f"EMAIL_SERVER_PASSWORD={NEW_SMTP}")
            if self.lose_rotate_answer:
                raise click.ClickException("operations.do: connection reset")
            return {"fingerprint": fp(NEW_SMTP), "length": 43}
        raise AssertionError(path)

    def call(self, method, path, body=None, **kw):
        assert method == "PATCH" and path == f"/clients/{CID}/rotations/rot-1"
        self.ledger.append((body["status"], body))
        return {}

    # GitLab
    def upload(self, rc_path, config):
        self.gitlab = Path(rc_path).read_text()

    # droplet
    @contextmanager
    def ssh(self, config):
        yield self

    def run(self, cmd, stream=False):
        if cmd == "true":
            return 0, "", ""
        if cmd.startswith("docker ps"):
            return 0, "\n".join(self.containers), ""
        if " printenv " in cmd:
            name, key = cmd.split()[2], cmd.split()[4]
            value = self.containers[name].get(key, "")
            return 0, hashlib.sha256(value.encode()).hexdigest() + "  -\n", ""
        if "smtplib" in cmd:
            return 0, "login ok\n", ""
        if cmd.startswith("docker logs"):
            return 0, f"{self.log_hits}\n", ""
        raise AssertionError(cmd)

    def deploy(self, ssh, config):
        if self.fail_deploy:
            self.fail_deploy -= 1
            raise click.ClickException("rollout: health gate failed")
        env = section_values(self.gitlab, "production")
        self.containers = {"web": {"NEXTAUTH_SECRET": env["NEXTAUTH_SECRET"], "EMAIL_SERVER_PASSWORD": env["EMAIL_SERVER_PASSWORD"]},
                           "api": {"NEXTAUTH_SECRET": env["NEXTAUTH_SECRET"], "SMTP_PASSWORD": env["SMTP_PASSWORD"]},
                           "db": {}}

    def deps(self):
        config = {"OPERATIONS_CLIENT_ID": CID, "DROPLET_IP": "192.0.2.10", "FRONTEND_URL": "https://app.example.com"}
        return engine.Deps(config, self, self.upload, self.ssh, self.deploy, lambda url: self.http)

    def statuses(self):
        return [s for s, _ in self.ledger]


@pytest.fixture
def world(tmp_path, monkeypatch):
    monkeypatch.setattr(engine.time, "sleep", lambda s: None)
    rc = tmp_path / ".operationsdorc"
    rc.write_text(RC)
    w = World(rc)
    w.gitlab = RC
    w.deploy(w, None)
    return w


def _section(w, key):
    return next(s for s in load_sections(w.rc_path, "production") if key in s.keys)


def test_standard_rotation_end_to_end(world):
    j = engine.rotate(world.rc_path, _section(world, "NEXTAUTH_SECRET"), "production", world.deps(), reason="incident")
    new = section_values(world.rc_path.read_text(), "production")["NEXTAUTH_SECRET"]
    assert len(new) == 43 and new != "old-secret" and j.fp_new == fp(new)
    assert world.stored == world.rc_path.read_text() == world.gitlab           # stored + GitLab = local
    assert all(env["NEXTAUTH_SECRET"] == new for name, env in world.containers.items() if name != "db")
    assert world.statuses() == ["started", "staged", "published", "deployed", "verified"]
    assert world.ledger[0][1]["fp_old"] == fp("old-secret") and world.ledger[0][1]["reason"] == "incident"
    assert not engine.journal_path(world.rc_path).exists()
    assert not list(world.rc_path.parent.glob(".operationsdorc.bak.*"))      # the old value is not left lying around
    assert all(new not in json.dumps(body) for _, body in world.ledger)       # only fingerprints reach the ledger


def test_a_local_rc_that_differs_from_the_stored_one_changes_nothing(world):
    world.stored = RC.replace("old-secret", "someone-elses-edit")
    with pytest.raises(RotationError, match="differs"):
        engine.rotate(world.rc_path, _section(world, "NEXTAUTH_SECRET"), "production", world.deps())
    assert world.rc_path.read_text() == RC and world.ledger == []


def test_a_failed_deploy_resumes_with_the_same_value(world):
    world.fail_deploy = 1
    with pytest.raises(RotationError, match="stopped after 'published'"):
        engine.rotate(world.rc_path, _section(world, "NEXTAUTH_SECRET"), "production", world.deps())
    staged = section_values(world.rc_path.read_text(), "production")["NEXTAUTH_SECRET"]
    assert engine.load_journal(world.rc_path).status == "published"
    j = engine.resume(world.rc_path, _section(world, "NEXTAUTH_SECRET"), world.deps())
    assert j.fp_new == fp(staged) == fp(section_values(world.rc_path.read_text(), "production")["NEXTAUTH_SECRET"])
    assert world.statuses()[-2:] == ["deployed", "verified"]


def test_a_verify_failure_stops_and_keeps_the_journal(world):
    world.log_hits = 3
    with pytest.raises(RotationError, match="JWEDecryptionFailed"):
        engine.rotate(world.rc_path, _section(world, "NEXTAUTH_SECRET"), "production", world.deps())
    assert engine.load_journal(world.rc_path).status == "deployed"
    assert "verified" not in world.statuses()


def test_a_second_rotation_while_a_journal_exists_is_refused(world):
    world.fail_deploy = 1
    with pytest.raises(RotationError):
        engine.rotate(world.rc_path, _section(world, "NEXTAUTH_SECRET"), "production", world.deps())
    with pytest.raises(RotationError, match="in progress"):
        engine.rotate(world.rc_path, _section(world, "NEXTAUTH_SECRET"), "production", world.deps())


def test_smtp2go_rotation_end_to_end(world):
    j = engine.rotate(world.rc_path, _section(world, "SMTP_PASSWORD"), "production", world.deps(), enable=True)
    values = section_values(world.rc_path.read_text(), "production")
    assert values["SMTP_PASSWORD"] == values["EMAIL_SERVER_PASSWORD"] == NEW_SMTP and j.fp_new == fp(NEW_SMTP)
    assert world.gitlab == world.rc_path.read_text() == world.stored
    assert world.statuses() == ["started", "applied", "staged", "published", "deployed", "verified"]
    assert ("POST", f"/user/clients/{CID}/sync") not in world.calls           # the stored rc was written by operations.do


def test_smtp2go_lost_answer_is_not_rolled_back_but_resumed(world):
    world.lose_rotate_answer = True
    with pytest.raises(RotationError, match="resume"):
        engine.rotate(world.rc_path, _section(world, "SMTP_PASSWORD"), "production", world.deps())
    journal = engine.load_journal(world.rc_path)
    assert journal.status == "applied" and journal.fp_new == fp(NEW_SMTP)
    world.lose_rotate_answer = False
    engine.resume(world.rc_path, _section(world, "SMTP_PASSWORD"), world.deps())
    assert section_values(world.rc_path.read_text(), "production")["SMTP_PASSWORD"] == NEW_SMTP
