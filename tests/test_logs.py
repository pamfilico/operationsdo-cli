"""`operationsdo droplet logs` — tail, search or attach to container logs, with secrets masked on the droplet.

The pipeline is built by a pure function, so most of this is string assertions; the redaction is
also EXECUTED here with the local sed when it is GNU-compatible, because a mask that compiles but
does not match is the failure that matters (a magic-link token in a log is a login).
"""

import shutil
import subprocess

import click
import pytest

from operations.commands import logs

CONFIG = {
    "DEPLOY_PATH": "/opt/app",
    "COMPOSE_FILE": "docker-compose.yml",
    "COMPOSE_FILE_REGISTRY": "devops/deploy/core/docker-compose.ocean-image.yml",
    "ENV_FILE": ".env.ocean",
}


class FakeSSH:
    def __init__(self, running=("trackersuite_frontend", "trackersuite_backend", "core-core-worker-1")):
        self.running = list(running)
        self.commands = []

    def run(self, command, stream=True):
        self.commands.append(command)
        if command.startswith("docker ps --format '{{.Names}}'"):
            return 0, "\n".join(self.running) + "\n", ""
        return 0, "", ""


def test_service_goes_through_compose_with_the_registry_file():
    cmd = logs.build_command(CONFIG, service="core-frontend", tail=50)
    assert "docker compose --env-file .env.ocean -f devops/deploy/core/docker-compose.ocean-image.yml" in cmd
    assert "logs --no-color --tail=50 core-frontend 2>&1" in cmd


def test_container_goes_through_docker_logs():
    cmd = logs.build_command(CONFIG, container="trackersuite_frontend", since="2h", timestamps=True)
    assert cmd.startswith("docker logs --tail=100 --since=2h --timestamps trackersuite_frontend 2>&1")


def test_follow_until_and_grep_with_context():
    cmd = logs.build_command(CONFIG, service="core-worker", follow=True, until="5m",
                             grep="email sent|smtp", context=2)
    assert "--until=5m" in cmd and "--follow" in cmd
    assert "grep --line-buffered -i -E -C 2 -- 'email sent|smtp' || true" in cmd
    # redaction runs BEFORE grep, so a match can never print an unmasked secret
    assert cmd.index("sed -u -E") < cmd.index("grep --line-buffered")


def test_raw_skips_redaction():
    assert "sed -u -E" not in logs.build_command(CONFIG, service="x", raw=True)


def test_stderr_is_folded_in():
    assert "2>&1 |" in logs.build_command(CONFIG, service="core-backend")


def test_service_and_container_together_is_refused():
    with pytest.raises(click.UsageError):
        logs.run(FakeSSH(), CONFIG, service="core-frontend", container="frontend")


def test_container_is_resolved_leniently():
    ssh = FakeSSH()
    logs.run(ssh, CONFIG, container="frontend", tail=10)
    assert ssh.commands[-1].startswith("docker logs --tail=10 trackersuite_frontend")


def test_list_shows_services_and_containers():
    ssh = FakeSSH()
    logs.run(ssh, CONFIG, list_services=True)
    assert any(" ps -a" in c for c in ssh.commands)
    assert any(c.startswith("docker ps --format") for c in ssh.commands)


def _gnu_sed():
    for name in ("gsed", "sed"):
        path = shutil.which(name)
        if path and "GNU" in subprocess.run([path, "--version"], capture_output=True, text=True).stdout:
            return path
    return None


@pytest.mark.skipif(_gnu_sed() is None, reason="needs GNU sed (the droplet's) to execute the masks")
@pytest.mark.parametrize("line, secret", [
    ("Magic Link URL: https://trackersuite.com/api/auth/callback/email?callbackUrl=x&token=0123456789abcdef0123456789abcdef01234567&email=a", "0123456789abcdef0123456789abcdef01234567"),
    ("      token: 'fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210',", "fedcba9876543210fedcba9876543210fedcba9876543210fedcba9876543210"),
    ("db postgresql://trackersuite:s3cr3tPass@host:25060/db", "s3cr3tPass"),
    ("EMAIL_SERVER_PASSWORD=hunter2hunter2", "hunter2hunter2"),
    ("Authorization: Bearer abc.def.ghi", "abc.def.ghi"),
    ("key AVNS_" + "Fake" * 5 + " here", "Fake" * 5),
])
def test_redaction_masks_real_secrets(line, secret):
    sed = _gnu_sed()
    args = [sed, "-u", "-E"]
    for expr in logs.REDACTIONS:
        args += ["-e", expr]
    out = subprocess.run(args, input=line + "\n", capture_output=True, text=True).stdout
    assert secret not in out, out
    assert "***" in out


@pytest.mark.skipif(_gnu_sed() is None, reason="needs GNU sed")
def test_redaction_leaves_ordinary_lines_alone():
    sed = _gnu_sed()
    args = [sed, "-u", "-E"]
    for expr in logs.REDACTIONS:
        args += ["-e", expr]
    line = "✅ Email sent successfully to: owner@example.com"
    assert subprocess.run(args, input=line + "\n", capture_output=True, text=True).stdout.strip() == line
