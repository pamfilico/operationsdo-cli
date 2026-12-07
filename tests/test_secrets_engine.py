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
        self.workdirs = {}        # name -> compose working dir, when not this app's
        self.fail_deploy = 0
        self.lose_rotate_answer = False
        self.http = 200
        self.log_hits = 0
        self.calls = []
        self.recreated = []
        self.deployed_with = []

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
            return 0, "\n".join(f"{n}|{self.workdirs.get(n, '/opt/myapp')}" for n in self.containers), ""
        if " printenv " in cmd and cmd.endswith(">/dev/null 2>&1"):
            name, key = cmd.split()[2], cmd.split()[4]
            return (0 if self.containers[name].get(key) else 1), "", ""
        if cmd.startswith("docker exec") and " env 2>/dev/null | while" in cmd:
            name = cmd.split()[2]
            return 0, "".join(f"{k} {fp(v)}\n" for k, v in self.containers[name].items()), ""
        if cmd.startswith("docker inspect"):
            name = cmd.split()[-1]
            return 0, f"myapp|/opt/myapp|/opt/myapp/compose.yml|{name}\n", ""
        if "--force-recreate" in cmd:
            self.recreated.append(cmd)
            for service in cmd.split("--force-recreate", 1)[1].split():
                self.containers[service] = self._env_for(service)
            return 0, "", ""
        if " printenv " in cmd:
            name, key = cmd.split()[2], cmd.split()[4]
            value = self.containers[name].get(key, "")
            return 0, hashlib.sha256(value.encode()).hexdigest() + "  -\n", ""
        if "smtplib" in cmd:
            return 0, "login ok\n", ""
        if cmd.startswith("docker logs"):
            return 0, f"{self.log_hits}\n", ""
        raise AssertionError(cmd)

    def _env_for(self, service):
        env = section_values(self.gitlab, "production")
        return {"web": {"NEXTAUTH_SECRET": env["NEXTAUTH_SECRET"], "EMAIL_SERVER_PASSWORD": env["EMAIL_SERVER_PASSWORD"]},
                "api": {"NEXTAUTH_SECRET": env["NEXTAUTH_SECRET"], "SMTP_PASSWORD": env["SMTP_PASSWORD"]},
                "db": {}}[service]

    def boot(self):
        self.containers = {name: self._env_for(name) for name in ("web", "api", "db")}

    def deploy(self, ssh, config):
        """Like a real rollout with unchanged images: the env file changes, the containers do not."""
        if self.fail_deploy:
            self.fail_deploy -= 1
            raise click.ClickException("rollout: health gate failed")
        self.deployed_with.append(config.get("NEXTAUTH_SECRET"))

    def deps(self):
        config = {"OPERATIONS_CLIENT_ID": CID, "DROPLET_IP": "192.0.2.10", "FRONTEND_URL": "https://app.example.com",
                  "NEXTAUTH_SECRET": "old-secret"}    # read at command start, before the value is staged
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
    w.boot()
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


def test_a_rollout_that_leaves_containers_on_the_old_env_is_fixed_by_recreating_the_holders(world):
    """2026-12-01: compose recreated nothing (same images), every container kept the old value."""
    engine.rotate(world.rc_path, _section(world, "NEXTAUTH_SECRET"), "production", world.deps())
    assert len(world.recreated) == 1 and world.recreated[0].endswith("--force-recreate api web")
    assert "-p myapp -f /opt/myapp/compose.yml" in world.recreated[0] and "db" not in world.recreated[0]


def test_resume_after_a_failed_verify_recreates_then_verifies(world, monkeypatch):
    real = engine._recreate_holders
    monkeypatch.setattr(engine, "_recreate_holders", lambda j, deps: None)    # the 0.54.0 behaviour
    with pytest.raises(RotationError, match="expected"):
        engine.rotate(world.rc_path, _section(world, "NEXTAUTH_SECRET"), "production", world.deps())
    assert engine.load_journal(world.rc_path).status == "deployed"
    monkeypatch.setattr(engine, "_recreate_holders", real)
    engine.resume(world.rc_path, _section(world, "NEXTAUTH_SECRET"), world.deps())
    assert world.statuses()[-1] == "verified" and world.recreated


def test_the_deploy_ships_the_staged_value_not_the_config_read_at_start(world):
    """2026-12-01: the env file on the droplet was written from the config read before staging."""
    engine.rotate(world.rc_path, _section(world, "NEXTAUTH_SECRET"), "production", world.deps())
    new = section_values(world.rc_path.read_text(), "production")["NEXTAUTH_SECRET"]
    assert world.deployed_with == [new]


# ── suite rcs: the rc holds X_<APP>, the container sees plain X ──────────────────────────────────

def test_user_keys_pair_a_suite_suffixed_password_with_its_suffixed_user():
    assert engine._user_keys(["SMTP_PASSWORD", "EMAIL_SERVER_PASSWORD_MYAPP"]) == ["SMTP_USER", "EMAIL_SERVER_USER_MYAPP"]
    with pytest.raises(RotationError, match="_PASSWORD"):
        engine._user_keys(["SMTP_SECRET"])


class _SuiteSSH:
    """One droplet: `web` reads the suite key under its plain name; `other` is another app."""

    def __init__(self, web_value, other_value="unrelated"):
        self.containers = {"web": {"EMAIL_SERVER_PASSWORD": web_value, "PATH": "/usr/bin"},
                           "other": {"EMAIL_SERVER_PASSWORD": other_value}}

    @contextmanager
    def factory(self, config):
        yield self

    def run(self, cmd, stream=False):
        if cmd.startswith("docker ps"):
            return 0, "\n".join(self.containers), ""
        if " env 2>/dev/null | while" in cmd:
            env = self.containers[cmd.split()[2]]
            return 0, "".join(f"{k} {fp(v)}\n" for k, v in env.items()), ""
        if "smtplib" in cmd:
            return 0, "login ok\n", ""
        raise AssertionError(cmd)


def _suite_journal():
    return engine.Journal(rotation_id="r", section="rotation:smtp2go", method="smtp2go",
                          keys=["EMAIL_SERVER_PASSWORD_MYAPP"], target="production", reason="", status="deployed",
                          fp_old=fp("old-pass"), fp_new=fp("new-pass"))


def _suite_section():
    from operations.secrets.sections import Section
    return Section(name="rotation:smtp2go", method="smtp2go", generator=None, keys=["EMAIL_SERVER_PASSWORD_MYAPP"], checks=[])


def test_verify_finds_a_suite_container_by_fingerprint_and_ignores_other_apps(tmp_path):
    ssh = _SuiteSSH("new-pass")
    deps = engine.Deps({}, None, None, ssh.factory, None, lambda url: 200)
    engine._verify(tmp_path / "rc", _suite_section(), _suite_journal(), deps, settle_s=0)


def test_verify_fails_while_any_container_still_holds_the_old_value(tmp_path):
    ssh = _SuiteSSH("old-pass")
    deps = engine.Deps({}, None, None, ssh.factory, None, lambda url: 200)
    with pytest.raises(RotationError, match="still the OLD value"):
        engine._verify(tmp_path / "rc", _suite_section(), _suite_journal(), deps, settle_s=0)


def test_recreating_the_holders_interpolates_from_the_deploy_env_file(world):
    """2026-12-05: without --env-file, a suite container's `NEXTAUTH_SECRET: ${NEXTAUTH_SECRET_CORE}` came
    up empty and the suite's site answered 500. The recreate must interpolate from the deploy's env file."""
    deps = world.deps()
    deps.config = {**deps.config, "DEPLOY_PATH": "/opt/myapp", "ENV_FILE": ".env.ocean"}
    engine.rotate(world.rc_path, _section(world, "NEXTAUTH_SECRET"), "production", deps)
    assert world.recreated and "--env-file /opt/myapp/.env.ocean" in world.recreated[0], world.recreated


def test_deploy_env_file_paths():
    assert engine._deploy_env_file({"DEPLOY_PATH": "/opt/x/", "ENV_FILE": ".env.do"}) == "/opt/x/.env.do"
    assert engine._deploy_env_file({"DEPLOY_PATH": "/opt/x"}) == "/opt/x/.env"
    assert engine._deploy_env_file({"ENV_FILE": "/abs/.env"}) is None


def test_smtp_login_is_tested_from_a_container_with_the_plain_name():
    """A suite container that carries only EMAIL_SERVER_PASSWORD_<APP> has no EMAIL_SERVER_HOST: the login
    test must run where the plain name is (2026-12-05: KeyError in a cron that only passed the keys through)."""
    import inspect
    src = inspect.getsource(engine._verify)
    assert "plain_holders" in src and 'var in ("SMTP_PASSWORD", "EMAIL_SERVER_PASSWORD")' in src


def _with_neighbour(world, env):
    world.containers["neighbour"] = env
    world.workdirs["neighbour"] = "/opt/myapp2"          # not under /opt/myapp, though it starts like it
    deps = world.deps()
    deps.config["DEPLOY_PATH"] = "/opt/myapp"
    return deps


def test_another_app_on_a_shared_host_is_never_recreated(world):
    """It has a key of the same NAME and its own value: not ours to touch, and not a failure either."""
    deps = _with_neighbour(world, {"EMAIL_SERVER_PASSWORD": "its-own", "EMAIL_SERVER_USER": "neighbour-prod"})
    engine.rotate(world.rc_path, _section(world, "SMTP_PASSWORD"), "production", deps)
    assert world.recreated and not any("neighbour" in cmd for cmd in world.recreated)
    assert world.containers["neighbour"]["EMAIL_SERVER_PASSWORD"] == "its-own"
    assert world.statuses()[-1] == "verified"


def test_another_app_still_on_the_old_value_is_reported_not_recreated(world):
    deps = _with_neighbour(world, {"EMAIL_SERVER_PASSWORD": "old-pass"})
    with pytest.raises(RotationError, match="another app on this host"):
        engine.rotate(world.rc_path, _section(world, "SMTP_PASSWORD"), "production", deps)
    assert not any("neighbour" in cmd for cmd in world.recreated)
