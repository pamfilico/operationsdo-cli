"""Shared hosts: a tenant's deploy never touches a neighbour (operations/tenancy.py)."""

import json
import subprocess

import click
import pytest

from operations import tenancy
from operations.commands import cleanup, registry, rollout, sync
from operations.config import LOCAL_ONLY_KEYS, flatten_to_env

TENANT = {
    "HOST": "pamfilico",
    "DROPLET_IP": "10.255.255.1",
    "DROPLET_USER": "root",
    "DEPLOY_PATH": "/opt/landingpage",
    "ENV_FILE": ".env.ocean",
    "COMPOSE_FILE_REGISTRY": "devops/landingpage/compose/ocean.yml",
    "REGISTRY_IMAGE": "registry.gitlab.com/pamfilico/landingpage/landingpage",
    "EDGE_SITE": "devops/landingpage/caddy/ocean/site.caddy",
    "HEALTHCHECK_URLS": "https://pamfili.co/api/health",
    "GITLAB_REPO_URL": "https://gitlab.com/pamfilico/landingpage.git",
    "GITLAB_BRANCH": "main",
    "GITLAB_TOKEN": "tok",
}
SOLO = {k: v for k, v in TENANT.items() if k not in ("HOST", "EDGE_SITE")}


class Box:
    """A fake droplet: records commands; ``host_json`` is what /etc/ops/host.json holds."""

    def __init__(self, host_json=None, edge_ok=True, last_good=""):
        self.host_json = host_json
        self.edge_ok = edge_ok
        self.last_good = last_good
        self.commands = []

    def run(self, cmd, stream=False):
        self.commands.append(cmd)
        if tenancy.HOST_JSON in cmd and cmd.startswith("cat "):
            return 0, json.dumps(self.host_json) if self.host_json else "", ""
        if cmd.startswith("cat ") and rollout.LAST_GOOD_FILE in cmd:
            return 0, self.last_good, ""
        if "caddy validate" in cmd:
            return 0, "EDGE_OK" if self.edge_ok else "EDGE_RESTORED", ""
        if "[ -d " in cmd:
            return 0, "exists", ""
        return 0, "", ""

    def upload_bytes(self, data, remote_path):
        self.commands.append(f"upload -> {remote_path}")

    def joined(self):
        return "\n".join(self.commands)


@pytest.fixture(autouse=True)
def _no_http(monkeypatch):
    monkeypatch.setattr(rollout, "failing_health_urls", lambda cfg: [])
    from operations import gitlab_access
    monkeypatch.setattr(gitlab_access, "has_access", lambda cfg: False)


def test_slug_is_the_deploy_dir_name():
    assert tenancy.slug(TENANT) == "landingpage"
    with pytest.raises(click.ClickException):
        tenancy.slug({**TENANT, "DEPLOY_PATH": "/opt/Bad Name"})


def test_tenant_rollout_locks_installs_edge_and_prunes_only_its_own_tags():
    box = Box(last_good="old1")
    rollout.run(box, TENANT, tag="new2")
    all_ = box.joined()
    up = next(c for c in box.commands if " up -d " in c)
    assert up.startswith("mkdir -p /var/lock && flock -w 900 /var/lock/ops.lock sh -c ")
    assert "export DOCKER_CONFIG=/opt/landingpage/.docker" in up
    assert "/srv/edge/sites/landingpage.caddy" in all_
    # never the host-wide prunes
    assert "image prune -a" not in all_ and "volume prune" not in all_
    prune = next(c for c in box.commands if "docker rmi" in c)
    assert "registry\\\\.gitlab\\\\.com/pamfilico/landingpage/landingpage/" in prune or \
           "registry\\.gitlab\\.com/pamfilico/landingpage/landingpage/" in prune
    assert "new2" in prune and "old1" in prune


def test_a_refused_edge_site_stops_the_release_before_any_container_changes():
    box = Box(edge_ok=False)
    with pytest.raises(click.ClickException, match="edge refused"):
        rollout.run(box, TENANT, tag="new2")
    assert not [c for c in box.commands if " up -d " in c]


def test_the_box_guards_itself_even_when_the_rc_forgets_HOST():
    box = Box(host_json={"host": "pamfilico", "tenants": ["landingpage"]})
    rollout.prune_disk(box, SOLO, keep=["t1"])
    assert "image prune -a" not in box.joined()
    with pytest.raises(click.ClickException, match="shared host 'pamfilico'"):
        tenancy.refuse_host_owned("harden", SOLO, box)


def test_a_single_app_droplet_keeps_the_old_behaviour():
    box = Box()
    rollout.run(box, SOLO, tag="new2")
    assert "docker image prune -a" in box.joined()
    assert "flock" not in box.joined()


def test_sync_never_sweeps_neighbours_and_full_cleanup_is_refused():
    box = Box()
    sync.run(box, TENANT, registry=True, keep_running=False)
    assert "xargs -r docker rm -f" not in box.joined()
    with pytest.raises(click.ClickException, match="refused on the shared host"):
        cleanup.run(Box(), TENANT, registry_mode=False)
    light = Box()
    cleanup.run(light, TENANT, registry_mode=True)
    assert "docker image prune -f" not in light.joined()


def test_registry_login_uses_the_tenants_own_docker_config(monkeypatch):
    from operations import gitlab_access

    class Cred:
        username, password, via_ops = "u", "p", False
    monkeypatch.setattr(gitlab_access, "machine_credential", lambda cfg, kind: Cred())
    box = Box()
    registry.run(box, TENANT)
    login = next(c for c in box.commands if "docker login" in c)
    assert "DOCKER_CONFIG=/opt/landingpage/.docker docker login" in login


def test_unreadable_host_json_counts_as_shared():
    class Garbled(Box):
        def run(self, cmd, stream=False):
            if tenancy.HOST_JSON in cmd:
                return 0, "{not json", ""
            return super().run(cmd, stream)
    assert tenancy.is_shared(Garbled(), SOLO)


def test_deploy_keys_and_host_plumbing_never_reach_the_env_file():
    for k in ("DROPLET_SSH_KEY_B64", "HOST", "EDGE_SITE"):
        assert k in LOCAL_ONLY_KEYS
    assert "BEGIN" not in flatten_to_env({"DROPLET_SSH_KEY_B64": "QkVHSU4=", "NODE_ENV": "production"})


def test_tagged_key_replace_keeps_every_other_line(tmp_path):
    """Run the real awk on a real file: only the exact tag is replaced."""
    ak = tmp_path / "authorized_keys"
    ak.write_text("ssh-ed25519 AAAhost ops-host\n"
                  "ssh-ed25519 AAAbg ops-breakglass\n"
                  "ssh-ed25519 AAAold ops-tenant:landingpage\n"
                  "ssh-ed25519 AAAn ops-tenant:landingpage-v2\n"
                  "ssh-rsa AAAhuman me@laptop\n")
    cmd = tenancy.set_tagged_key_cmd("ops-tenant:landingpage", "ssh-ed25519 AAAnew ops-tenant:landingpage")
    cmd = cmd.replace(tenancy.AUTHORIZED_KEYS, str(ak)).replace("install -d -m 700 /root/.ssh && ", "")
    out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True)
    assert "KEY_OK" in out.stdout
    lines = ak.read_text().splitlines()
    assert "ssh-ed25519 AAAold ops-tenant:landingpage" not in lines
    assert lines.count("ssh-ed25519 AAAnew ops-tenant:landingpage") == 1
    for keep in ("ops-host", "ops-breakglass", "ops-tenant:landingpage-v2", "me@laptop"):
        assert any(ln.endswith(keep) for ln in lines), keep
    removed = tenancy.set_tagged_key_cmd("ops-tenant:landingpage", None)
    removed = removed.replace(tenancy.AUTHORIZED_KEYS, str(ak)).replace("install -d -m 700 /root/.ssh && ", "")
    subprocess.run(["sh", "-c", removed], check=True, capture_output=True)
    assert not any(ln.endswith(" ops-tenant:landingpage") for ln in ak.read_text().splitlines())


def test_edge_install_restores_the_previous_site_when_validation_fails(tmp_path):
    """Run the real shell with a fake `docker` whose validate fails."""
    sites = tmp_path / "sites"; sites.mkdir()
    deploy = tmp_path / "opt" / "landingpage"; (deploy / "devops").mkdir(parents=True)
    (deploy / "devops" / "site.caddy").write_text("broken {\n")
    (sites / "landingpage.caddy").write_text("pamfili.co { reverse_proxy x:3000 }\n")
    bindir = tmp_path / "bin"; bindir.mkdir()
    (bindir / "docker").write_text("#!/bin/sh\ncase \"$*\" in *validate*) exit 1;; esac\nexit 0\n")
    (bindir / "docker").chmod(0o755)
    cfg = {**TENANT, "DEPLOY_PATH": str(deploy), "EDGE_SITE": "devops/site.caddy"}
    cmd = tenancy.edge_install_cmd(cfg).replace(tenancy.EDGE_SITES_DIR, str(sites))
    out = subprocess.run(["sh", "-c", cmd], capture_output=True, text=True,
                         env={"PATH": f"{bindir}:/usr/bin:/bin"})
    assert "EDGE_RESTORED" in out.stdout
    assert (sites / "landingpage.caddy").read_text().startswith("pamfili.co")
    assert not (sites / "landingpage.caddy.prev").exists()
