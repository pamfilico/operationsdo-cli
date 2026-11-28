"""Tests for `operationsdo stack sync` — in particular that its teardown spares the CI runner."""

from operations.commands import sync


class FakeSSH:
    """Records every command run, so tests can assert on the teardown shape."""

    def __init__(self, repo_exists=True):
        self.commands = []
        self._repo_exists = repo_exists

    def run(self, cmd, stream=False):
        self.commands.append(cmd)
        if "command -v git" in cmd:
            return 0, "/usr/bin/git", ""
        if ".git" in cmd and "echo" in cmd:
            return 0, "exists" if self._repo_exists else "not-exists", ""
        return 0, "", ""


CONFIG = {
    "DROPLET_IP": "10.0.0.1",
    "DROPLET_USER": "root",
    "DROPLET_PASSWORD": "x",
    "GITLAB_REPO_URL": "https://gitlab.com/ns/proj.git",
    "GITLAB_BRANCH": "main",
    "DEPLOY_PATH": "/opt/app",
    "ENV_FILE": ".env.do",
    "COMPOSE_FILE_REGISTRY": "devops/deploy/app/docker-compose.ocean-image.yml",
}


def _teardown_cmd(ssh):
    return next((c for c in ssh.commands if "docker rm -f" in c), None)


def test_teardown_never_removes_every_container():
    """The bare `docker ps -aq | xargs docker rm -f` deleted the CI runner mid-deploy.

    With the runner on the droplet (`operationsdo runner`), that made the deploy kill the
    job executing it — the stack stayed down and there was no CI left to fix it
    (adsapp, 2026-08-26). The sweep must be filtered, never wholesale.
    """
    ssh = FakeSSH()
    sync.run(ssh, CONFIG, registry=True)
    cmd = _teardown_cmd(ssh)
    assert cmd is not None, "expected a teardown command"
    assert "docker ps -aq | xargs -r docker rm -f" not in cmd


def test_teardown_excludes_the_runner_and_its_job_containers():
    ssh = FakeSSH()
    sync.run(ssh, CONFIG, registry=True)
    cmd = _teardown_cmd(ssh)
    assert "gitlab-runner" in cmd
    assert "runner-.*-project-" in cmd
    assert "grep -vi" in cmd, "the runner names must be EXCLUDED, not selected"


def test_rollout_mode_tears_nothing_down():
    """keep_running=True is what a health-gated rollout passes; it must not touch containers."""
    ssh = FakeSSH()
    sync.run(ssh, CONFIG, registry=True, keep_running=True)
    assert _teardown_cmd(ssh) is None
    assert not any("compose" in c and "down" in c for c in ssh.commands)


def test_non_rollout_still_brings_the_compose_project_down():
    """The scoped sweep is additional to `compose down`, not a replacement for it."""
    ssh = FakeSSH()
    sync.run(ssh, CONFIG, registry=True)
    assert any("compose" in c and "down" in c for c in ssh.commands)
