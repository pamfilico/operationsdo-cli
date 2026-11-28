"""`operationsdo droplet exec` — run a command in a container on the droplet.

`operationsdo droplet ssh` is interactive and takes no command, so every operational one-liner was a
hand-rolled `ssh -i <key> root@<ip> "docker exec ..."` with the host and key copied out
of the rc by hand. Lenient container matching is the part worth testing: a wrong guess
would run a migration in the wrong container.
"""

import click
import pytest

from operations.commands import exec_in


class FakeSSH:
    def __init__(self, running):
        self.running = running
        self.commands = []
        self.code = 0

    def run(self, command, stream=True):
        self.commands.append(command)
        if command.startswith("docker ps"):
            return 0, "\n".join(self.running) + "\n", ""
        return self.code, "", "boom" if self.code else ""


RUNNING = ["qctms2_backend", "qctms2_mariadb", "qctms2_frontend", "qctms2_caddy"]


def test_exact_name_wins():
    assert exec_in.resolve_container(FakeSSH(RUNNING), "qctms2_backend") == "qctms2_backend"


def test_substring_resolves_when_unique():
    assert exec_in.resolve_container(FakeSSH(RUNNING), "backend") == "qctms2_backend"
    assert exec_in.resolve_container(FakeSSH(RUNNING), "mariadb") == "qctms2_mariadb"


def test_ambiguous_substring_is_refused_not_guessed():
    ssh = FakeSSH(["app_worker_1", "app_worker_2"])
    with pytest.raises(click.ClickException) as exc:
        exec_in.resolve_container(ssh, "worker")
    assert "several" in str(exc.value)


def test_unknown_container_lists_what_is_running():
    with pytest.raises(click.ClickException) as exc:
        exec_in.resolve_container(FakeSSH(RUNNING), "nope")
    assert "qctms2_backend" in str(exc.value)


def test_no_containers_at_all():
    with pytest.raises(click.ClickException):
        exec_in.resolve_container(FakeSSH([]), "backend")


def test_command_is_quoted_and_targeted():
    ssh = FakeSSH(RUNNING)
    exec_in.run(ssh, "backend", ["python", "app/database/addtriggers.py"])
    call = ssh.commands[-1]
    assert call.startswith("docker exec -i qctms2_backend ")
    assert "app/database/addtriggers.py" in call


def test_arguments_with_spaces_survive():
    ssh = FakeSSH(RUNNING)
    exec_in.run(ssh, "mariadb", ["mariadb", "-e", "SHOW TRIGGERS; SELECT 1"])
    call = ssh.commands[-1]
    # A naive join would let the shell split this into three arguments.
    assert "'SHOW TRIGGERS; SELECT 1'" in call


def test_workdir_and_user_are_passed():
    ssh = FakeSSH(RUNNING)
    exec_in.run(ssh, "backend", ["ls"], workdir="/code", user="appuser")
    call = ssh.commands[-1]
    assert "-w /code" in call and "-u appuser" in call


def test_nonzero_exit_raises():
    ssh = FakeSSH(RUNNING)
    ssh.code = 2
    with pytest.raises(click.ClickException) as exc:
        exec_in.run(ssh, "backend", ["false"])
    assert "exited 2" in str(exc.value)
