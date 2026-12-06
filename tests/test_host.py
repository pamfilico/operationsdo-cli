"""`operationsdo host` — apply diffs/reconciles, tenant add writes the tenant rc, nothing prints keys."""

import base64
import json

import pytest
from click.testing import CliRunner

from operations import tenancy
from operations.commands import host as host_mod
from operations.config import load_config


def _host_rc(tmp_path):
    hp_priv, hp_pub = tenancy.new_keypair(tenancy.KEY_TAG_HOST)
    _, bg_pub = tenancy.new_keypair(tenancy.KEY_TAG_BREAKGLASS)
    p = tmp_path / "pamfilico.host.operationsdorc"
    p.write_text(
        "[DEFAULT]\nOPERATIONS_CLIENT_ID=pamfilico\n\n[production]\nDROPLET_IP=10.255.255.9\nDROPLET_USER=root\n"
        f"DROPLET_SSH_KEY_B64={base64.b64encode(hp_priv.encode()).decode()}\n\n[host]\nHOST_NAME=pamfilico\n"
        f"DROPLET_NAME=pamfilico-1\nHOST_PUBLIC_KEY={hp_pub}\nBREAKGLASS_PUBLIC_KEY={bg_pub}\n"
        f"BREAKGLASS_FINGERPRINT={host_mod.fingerprint(bg_pub)}\n")
    return p


TENANT_RC = """[DEFAULT]
OPERATIONS_CLIENT_ID=pamfilico-landingpage
COMPOSE_FILE_REGISTRY=devops/landingpage/compose/ocean.yml
ENV_FILE=.env.ocean

[production]
HOST=pamfilico
DROPLET_IP=
DROPLET_SSH_KEY_B64=
DEPLOY_PATH=/opt/landingpage
EDGE_SITE=devops/landingpage/caddy/ocean/site.caddy
REGISTRY_IMAGE=registry.gitlab.com/pamfilico/landingpage/landingpage
"""


class FakeBox:
    instances = []

    def __init__(self, *, host, user, password, pkey, verbose=False, **kw):
        self.pkey, self.commands = pkey, []
        FakeBox.instances.append(self)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def run(self, cmd, stream=False):
        self.commands.append(cmd)
        if cmd.startswith("cat ") and tenancy.HOST_JSON in cmd:
            return 0, json.dumps({"host": "pamfilico", "tenants": {}}), ""
        if "TENANT_OK" in cmd:
            return 0, "KEY_OK\nTENANT_OK", ""
        if "echo key-auth-ok" in cmd:
            return 0, "key-auth-ok", ""
        return 1, "", ""   # every profile check "drifts"


@pytest.fixture
def box(monkeypatch):
    FakeBox.instances = []
    monkeypatch.setattr(host_mod, "SSHConnection", FakeBox)
    return FakeBox


def test_apply_without_yes_shows_drift_and_changes_nothing(tmp_path, box):
    res = CliRunner().invoke(host_mod.host_group, ["apply", "pamfilico", "--host-rc", str(_host_rc(tmp_path))],
                             obj={})
    assert res.exit_code == 0, res.output
    assert "DRIFT" in res.output and "--yes" in res.output
    applied = [c for b in box.instances for c in b.commands if "flock" in c]
    assert applied == []


def test_tenant_add_writes_host_ip_and_its_own_key_into_the_tenant_rc(tmp_path, box):
    rc = tmp_path / "landingpage.operationsdorc"
    rc.write_text(TENANT_RC)
    res = CliRunner().invoke(host_mod.host_group, ["tenant", "add", "pamfilico", "--rc", str(rc), "--no-push",
                                                   "--host-rc", str(_host_rc(tmp_path))], obj={})
    assert res.exit_code == 0, res.output
    cfg = load_config(rc, "production")
    assert cfg["HOST"] == "pamfilico" and cfg["DROPLET_IP"] == "10.255.255.9"
    key = base64.b64decode(cfg["DROPLET_SSH_KEY_B64"]).decode()
    assert "OPENSSH PRIVATE KEY" in key
    assert key not in res.output and cfg["DROPLET_SSH_KEY_B64"] not in res.output
    # on the box: only our tagged line, our dir, host.json — under the lock
    cmd = next(c for c in box.instances[0].commands if "TENANT_OK" in c)
    assert cmd.startswith("mkdir -p /var/lock && flock")
    assert "ops-tenant:landingpage" in cmd and "/opt/landingpage" in cmd
    # the second connection logged in with the NEW tenant key, not the host's
    assert box.instances[1].pkey is not box.instances[0].pkey
    assert (rc.stat().st_mode & 0o777) == 0o600


def test_tenant_add_refuses_an_rc_on_another_host(tmp_path, box):
    rc = tmp_path / "x.operationsdorc"
    rc.write_text(TENANT_RC.replace("HOST=pamfilico", "HOST=other"))
    res = CliRunner().invoke(host_mod.host_group, ["tenant", "add", "pamfilico", "--rc", str(rc), "--no-push",
                                                   "--host-rc", str(_host_rc(tmp_path))], obj={})
    assert res.exit_code != 0 and "HOST=other" in res.output
    assert box.instances == []


def test_fingerprint_matches_ssh_keygen_format():
    _, pub = tenancy.new_keypair("c")
    fp = host_mod.fingerprint(pub)
    assert fp.startswith("SHA256:") and "=" not in fp and len(fp) == 50


def test_host_resize_sequence(monkeypatch):
    from types import SimpleNamespace
    from click.testing import CliRunner
    from operations.commands import host as H

    calls, state = [], {"status": "active"}

    class M:
        def get(self, mid):
            return {"status": state["status"], "size": "s-1vcpu-2gb"}
        def sizes(self, region=None):
            return [{"slug": "s-2vcpu-4gb", "monthly_usd": 24}]
        def act(self, mid, action, **kw):
            calls.append((action, kw))
            if action == "power_off":
                state["status"] = "off"
            return {"action_id": len(calls)}
        def wait_for_action(self, mid, aid, timeout=0):
            return {"status": "completed"}
        def wait_until_active(self, mid, timeout=0):
            return {}

    class SSH:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def run(self, cmd, stream=False):
            return 0, ("2 3915" if "nproc" in cmd else ""), ""

    saved = {}
    rc = SimpleNamespace(text="[host]\nSIZE=s-1vcpu-2gb\n", save=lambda **kw: saved.setdefault("ok", True))
    monkeypatch.setattr(H, "load_host", lambda *a, **k: rc)
    monkeypatch.setattr(H, "_require_host", lambda h: {"DROPLET_ID": "7", "DROPLET_NAME": "b", "REGION": "fra1"})
    monkeypatch.setattr(H, "api_for", lambda *a, **k: SimpleNamespace(sdk=SimpleNamespace(machines=M())))
    monkeypatch.setattr(H, "_ssh", lambda *a, **k: SSH())
    monkeypatch.setattr(H, "_wait_ssh", lambda *a, **k: None)
    monkeypatch.setattr(H.time, "sleep", lambda s: None)
    monkeypatch.setattr(H.time, "monotonic", iter(range(0, 10**6, 100)).__next__)

    res = CliRunner().invoke(H.host_group, ["resize", "pamfilico", "--size", "s-2vcpu-4gb", "--yes"])
    assert res.exit_code == 0, res.output
    assert [c[0] for c in calls] == ["power_off", "resize", "power_on"]
    assert calls[1][1] == {"size": "s-2vcpu-4gb"}          # CPU/RAM only unless --disk
    assert "SIZE=s-2vcpu-4gb" in rc.text and saved
