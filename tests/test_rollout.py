"""Tests for `operationsdo stack deploy --rollout` — the health gate and the rollback path."""

import click
import pytest

from operations.commands import rollout

CONFIG = {
    "DROPLET_IP": "10.255.255.1",
    "DROPLET_USER": "root",
    "DROPLET_PASSWORD": "pw",
    "DEPLOY_PATH": "/opt/app",
    "ENV_FILE": ".env.do",
    "COMPOSE_FILE_REGISTRY": "devops/deploy/app/docker-compose.ocean-image.yml",
    "HEALTHCHECK_URLS": "https://example.com/health",
}

# sync() needs these; the pipeline tests below exercise the real sync path.
PIPELINE_CONFIG = {
    **CONFIG,
    "GITLAB_REPO_URL": "https://gitlab.com/ns/app.git",
    "GITLAB_BRANCH": "main",
    "GITLAB_TOKEN": "tok",
}


class FakeSSH:
    """Records commands; `up_results` queues exit codes for successive compose ups."""

    def __init__(self, last_good="", up_results=None):
        self.last_good = last_good
        self.up_results = list(up_results or [])
        self.commands = []

    def run(self, cmd, stream=False):
        self.commands.append(cmd)
        if cmd.startswith("cat ") and rollout.LAST_GOOD_FILE in cmd:
            return 0, self.last_good, ""
        if " up -d " in cmd:
            code = self.up_results.pop(0) if self.up_results else 0
            return code, "", ""
        if cmd.startswith("printf"):
            return 0, "", ""
        if "docker ps" in cmd:
            return 0, "app_web|reg/app:abc123\napp_redis|redis:7-alpine\n", ""
        return 0, "", ""

    def upload_bytes(self, data, remote_path):
        self.commands.append(f"upload -> {remote_path}")

    def ups(self):
        return [c for c in self.commands if " up -d " in c]


def _no_http(monkeypatch, failing=None):
    monkeypatch.setattr(rollout, "failing_health_urls", lambda cfg: list(failing or []))


# ── last-good state ─────────────────────────────────────────────────────────────
def test_missing_last_good_reads_as_none():
    assert rollout.read_last_good(FakeSSH(last_good=""), CONFIG) is None


def test_last_good_is_stripped():
    assert rollout.read_last_good(FakeSSH(last_good="abc123\n"), CONFIG) == "abc123"


def test_write_last_good_targets_deploy_path():
    ssh = FakeSSH()
    rollout.write_last_good(ssh, CONFIG, "abc123")
    assert any("/opt/app/.ops-last-good-tag" in c for c in ssh.commands)


def test_running_image_tags_parses_docker_ps():
    tags = rollout.running_image_tags(FakeSSH(), CONFIG)
    assert tags["app_web"] == "reg/app:abc123"


# ── the compose command itself ──────────────────────────────────────────────────
def test_compose_up_pins_tag_and_waits():
    ssh = FakeSSH()
    rollout.compose_up_wait(ssh, CONFIG, "abc123", registry=True, wait_timeout=90)
    cmd = ssh.ups()[0]
    # IMAGE_TAG pin stays in front; the docker compose is now wrapped in `timeout` so a hung pull
    # can't wedge the deploy (pull budget = wait_timeout + 900 by default).
    assert "IMAGE_TAG=abc123 timeout -k 30 990 docker compose" in cmd
    assert "--wait --wait-timeout 90" in cmd
    assert "--env-file .env.do" in cmd
    # images are pulled first, so `up` itself never pulls
    assert "--pull never" in cmd and "--pull always" not in cmd


def test_images_are_pulled_once_each_one_at_a_time_before_up():
    ssh = FakeSSH()
    rollout.compose_up_wait(ssh, CONFIG, "abc123", registry=True, wait_timeout=90)
    pull = next(i for i, c in enumerate(ssh.commands) if "config --images" in c)
    up = next(i for i, c in enumerate(ssh.commands) if " up -d " in c)
    assert pull < up
    cmd = ssh.commands[pull]
    assert "IMAGE_TAG=abc123 docker compose --env-file .env.do" in cmd
    assert "sort -u" in cmd                                 # each distinct image once
    assert 'for i in "$@"; do' in cmd and 'docker pull -q "$i"' in cmd   # sequential
    assert "timeout -k 30 990 " in cmd                      # bounded like up


class _PullFails(FakeSSH):
    def __init__(self, code, **kw):
        super().__init__(**kw)
        self.code = code

    def run(self, cmd, stream=False):
        if "config --images" in cmd:
            self.commands.append(cmd)
            return self.code, "", ""
        return super().run(cmd, stream)


@pytest.mark.parametrize("code,expected", [(1, rollout.PULL_FAILED), (124, 124), (137, 124)])
def test_a_failed_pull_never_reaches_up(code, expected):
    ssh = _PullFails(code)
    assert rollout.compose_up_wait(ssh, CONFIG, "abc123", registry=True, wait_timeout=90) == expected
    assert ssh.ups() == []                                  # nothing recreated


def test_a_failed_pull_is_reported_as_a_pull(monkeypatch):
    _no_http(monkeypatch)
    ssh = _PullFails(1, last_good="")
    with pytest.raises(click.ClickException):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    assert ssh.ups() == []


def test_non_registry_deploy_does_not_pre_pull():
    ssh = FakeSSH()
    rollout.compose_up_wait(ssh, CONFIG, "abc123", registry=False, wait_timeout=90)
    assert not any("config --images" in c for c in ssh.commands)


def test_compose_up_timeout_is_configurable():
    assert rollout.compose_up_timeout({}, 180) == 180 + 900
    assert rollout.compose_up_timeout({"COMPOSE_UP_TIMEOUT_SECONDS": "1200"}, 180) == 1200
    assert rollout.compose_up_timeout({"COMPOSE_UP_TIMEOUT_SECONDS": "bad"}, 180) == 180 + 900


def _reclaims(ssh):
    return [i for i, c in enumerate(ssh.commands) if "docker rmi" in c]


class _Disk(FakeSSH):
    """Answers the clean-up with this much free disk (GB)."""

    def __init__(self, free, **kw):
        super().__init__(**kw)
        self.free = free

    def run(self, cmd, stream=False):
        if "docker rmi" in cmd:
            self.commands.append(cmd)
            return 0, f"free_kb=1000:{int(self.free * 1024 ** 2)}\r\n", ""
        return super().run(cmd, stream)


def test_old_images_go_before_the_pull_and_after_a_healthy_release(monkeypatch):
    _no_http(monkeypatch)
    ssh = _Disk(20, last_good="old111", up_results=[0])
    rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    pull = next(i for i, c in enumerate(ssh.commands) if "config --images" in c)
    up = next(i for i, c in enumerate(ssh.commands) if " up -d " in c)
    before, after = _reclaims(ssh)
    assert before < pull < up < after
    assert not any("volume prune" in c or "prune -a" in c for c in ssh.commands)


def test_a_full_disk_stops_the_release_before_anything_changes(monkeypatch):
    _no_http(monkeypatch)
    ssh = _Disk(0.6, last_good="old111")
    with pytest.raises(click.ClickException, match="disk is full: 0.6 GB free"):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    assert ssh.ups() == [] and not any("config --images" in c for c in ssh.commands)


def test_the_space_a_release_needs_is_configurable(monkeypatch):
    _no_http(monkeypatch)
    ssh = _Disk(0.6, last_good="old111")
    rollout.run(ssh, {**CONFIG, "ROLLOUT_MIN_FREE_GB": "0.5"}, tag="new222", wait_timeout=10)
    assert len(ssh.ups()) == 1


def test_a_pull_that_fills_the_disk_is_named_and_not_retried(monkeypatch, capsys):
    _no_http(monkeypatch)
    ssh = _PullFails(rollout.DISK_FULL, last_good="")
    with pytest.raises(click.ClickException):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    assert "disk is full" in capsys.readouterr().err and ssh.ups() == []
    pull = next(c for c in ssh.commands if "config --images" in c)
    assert f'*"no space left on device"*) exit {rollout.DISK_FULL};;' in pull


def test_disable_image_prune_skips(monkeypatch):
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="old111", up_results=[0])
    rollout.run(ssh, {**CONFIG, "DISABLE_IMAGE_PRUNE": "1"}, tag="new222", wait_timeout=10)
    assert _reclaims(ssh) == []


def test_a_failed_release_is_not_followed_by_a_second_clean_up(monkeypatch):
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="old111", up_results=[1, 0])
    with pytest.raises(click.ClickException):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    assert len(_reclaims(ssh)) == 1


def test_rollout_never_runs_compose_down():
    """The whole point: a rollout must not tear the stack down."""
    ssh = FakeSSH()
    rollout.compose_up_wait(ssh, CONFIG, "abc123", registry=True, wait_timeout=10)
    assert not any(" down" in c for c in ssh.commands)


# ── happy path ──────────────────────────────────────────────────────────────────
def test_success_records_last_good(monkeypatch):
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="old111", up_results=[0])
    rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    assert any("new222" in c for c in ssh.commands if c.startswith("printf"))


def test_success_deploys_once(monkeypatch):
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="old111", up_results=[0])
    rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    assert len(ssh.ups()) == 1


# ── unhealthy containers → rollback ─────────────────────────────────────────────
def test_unhealthy_containers_roll_back(monkeypatch):
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="old111", up_results=[1, 0])   # new fails, rollback ok
    with pytest.raises(click.ClickException, match="rolled back to old111"):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    ups = ssh.ups()
    assert "IMAGE_TAG=new222" in ups[0]
    assert "IMAGE_TAG=old111" in ups[1]


def test_failed_release_still_exits_nonzero(monkeypatch):
    """A rolled-back deploy is still a failed deploy — CI must not see success."""
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="old111", up_results=[1, 0])
    with pytest.raises(click.ClickException):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)


def test_rollback_does_not_record_failed_tag(monkeypatch):
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="old111", up_results=[1, 0])
    with pytest.raises(click.ClickException):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    assert not any("new222" in c for c in ssh.commands if c.startswith("printf"))


# ── healthy containers but the site is not serving → rollback ──────────────────
def test_failing_health_url_rolls_back(monkeypatch):
    calls = {"n": 0}

    def fake(cfg):
        calls["n"] += 1
        return ["https://example.com/health [503]"] if calls["n"] == 1 else []

    monkeypatch.setattr(rollout, "failing_health_urls", fake)
    ssh = FakeSSH(last_good="old111", up_results=[0, 0])
    with pytest.raises(click.ClickException, match="rolled back"):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    assert len(ssh.ups()) == 2


# ── nothing to roll back to ─────────────────────────────────────────────────────
def test_no_last_good_does_not_roll_back(monkeypatch):
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="", up_results=[1])
    with pytest.raises(click.ClickException, match="NO recorded last-known-good"):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    assert len(ssh.ups()) == 1          # did not blindly redeploy anything


def test_same_tag_as_last_good_does_not_loop(monkeypatch):
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="same", up_results=[1])
    with pytest.raises(click.ClickException, match="also the recorded last-known-good"):
        rollout.run(ssh, CONFIG, tag="same", wait_timeout=10)
    assert len(ssh.ups()) == 1


def test_rollback_failure_says_the_site_is_UP_when_it_is(monkeypatch):
    """A failure before any container is replaced — a denied pull, a registry 403 —
    aborts `compose up` with the previous release still running and serving.

    Claiming an outage there sends someone to an incident that is not happening.
    It did exactly that once while operations.do was answering 200 with a healthy
    database, which is how this test came to exist.
    """
    _no_http(monkeypatch)                                   # health URLs all serving
    ssh = FakeSSH(last_good="old111", up_results=[1, 1])    # release AND rollback fail
    with pytest.raises(click.ClickException, match="THE SITE IS NOT DOWN"):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)


def test_rollback_failure_says_the_site_is_DOWN_when_it_is(monkeypatch):
    """The other half. When the URLs really are failing, say so and name them —
    an operator should not have to check for themselves."""
    _no_http(monkeypatch, failing=["https://example.com/health"])
    ssh = FakeSSH(last_good="old111", up_results=[1, 1])
    with pytest.raises(click.ClickException, match="The site IS down"):
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)


def test_the_outage_message_names_the_failing_urls(monkeypatch):
    _no_http(monkeypatch, failing=["https://a/health", "https://b/health"])
    ssh = FakeSSH(last_good="old111", up_results=[1, 1])
    with pytest.raises(click.ClickException) as exc:
        rollout.run(ssh, CONFIG, tag="new222", wait_timeout=10)
    assert "https://a/health" in str(exc.value)
    assert "https://b/health" in str(exc.value)


# ── manual rollback ─────────────────────────────────────────────────────────────
def test_manual_rollback_uses_last_good(monkeypatch):
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="old111", up_results=[0])
    rollout.rollback(ssh, CONFIG, wait_timeout=10)
    assert "IMAGE_TAG=old111" in ssh.ups()[0]


def test_manual_rollback_explicit_tag(monkeypatch):
    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="old111", up_results=[0])
    rollout.rollback(ssh, CONFIG, to="chosen", wait_timeout=10)
    assert "IMAGE_TAG=chosen" in ssh.ups()[0]


def test_manual_rollback_without_target_raises():
    with pytest.raises(click.ClickException, match="No tag given"):
        rollout.rollback(FakeSSH(last_good=""), CONFIG)


def test_manual_rollback_to_broken_tag_is_not_recorded(monkeypatch):
    _no_http(monkeypatch, failing=["https://example.com/health [502]"])
    ssh = FakeSSH(last_good="old111", up_results=[0])
    with pytest.raises(click.ClickException, match="health URLs failing"):
        rollout.rollback(ssh, CONFIG, to="broken", wait_timeout=10)
    assert not any("broken" in c for c in ssh.commands if c.startswith("printf"))


# ── the whole pipeline must never tear the stack down in rollout mode ───────────
def test_deploy_rollout_never_tears_the_stack_down(monkeypatch):
    """Regression: sync() used to `compose down` + `docker rm -f` every container
    after the git reset, which would take the site down before `up --wait` ran AND
    destroy the containers a rollback needs."""
    from operations.commands import deploy as deploy_mod

    _no_http(monkeypatch)
    ssh = FakeSSH(last_good="old111", up_results=[0])
    # sync's git work and registry login are not what this test is about.
    monkeypatch.setattr(deploy_mod.registry, "run", lambda *a, **k: None)

    deploy_mod.run(
        ssh, PIPELINE_CONFIG,
        registry_mode=True, rollout_mode=True, tag="new222", wait_timeout=10,
    )

    teardown = [c for c in ssh.commands if " down" in c or "docker rm -f" in c]
    assert teardown == [], f"rollout tore the stack down: {teardown}"


def test_deploy_without_rollout_still_tears_down(monkeypatch):
    """The default path must keep its existing behaviour."""
    from operations.commands import deploy as deploy_mod

    ssh = FakeSSH(last_good="", up_results=[0])
    monkeypatch.setattr(deploy_mod.registry, "run", lambda *a, **k: None)
    monkeypatch.setattr(deploy_mod.upload_env, "run", lambda *a, **k: None)

    deploy_mod.run(ssh, PIPELINE_CONFIG, registry_mode=True, rollout_mode=False)

    assert any(" down" in c for c in ssh.commands)


def test_pull_retries_a_freshly_minted_token():
    from operations.commands import rollout, sync
    cmds = []

    class FakeSSH:
        def run(self, cmd, stream=True):
            cmds.append(cmd)
            return 0, "", ""

    rollout.pull_images_sequentially(FakeSSH(), {"DEPLOY_PATH": "/opt/x"}, "t", timeout_s=60)
    assert f"[ $n -ge {sync.CRED_RETRIES} ] && exit 1" in cmds[0]


def test_sync_retried_shape():
    from operations.commands import sync
    c = sync.retried("git fetch --all", tries=3, sleep=1)
    assert c.startswith("n=0; until git fetch --all; do") and "[ $n -ge 3 ] && exit 1" in c


def test_tenant_pull_loop_gets_docker_config_outside_the_subshell():
    from operations.commands import rollout
    cmds = []

    class FakeSSH:
        def run(self, cmd, stream=True):
            cmds.append(cmd)
            return 0, "", ""

    cfg = {"DEPLOY_PATH": "/opt/site", "HOST": "h"}
    rollout.pull_images_sequentially(FakeSSH(), cfg, "t", timeout_s=60)
    head = cmds[0].split("imgs=$(", 1)[0]
    assert "export DOCKER_CONFIG=/opt/site/.docker;" in head
