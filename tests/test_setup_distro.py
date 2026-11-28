"""`operationsdo droplet setup` must install Docker from the droplet's OWN distribution's repo.

Hardcoding Ubuntu made `setup` fail on Debian at `apt update`, several steps
after the actual mistake, with a bare 404. These tests pin the resolution rules
and the two things the generated commands must always contain.
"""

import click
import pytest

from operations.config import LOCAL_ONLY_KEYS, flatten_to_env
from operations.commands import setup


class FakeSSH:
    """Answers the /etc/os-release probe; records every other command."""

    def __init__(self, os_release="debian|trixie|", probe_exit=0):
        self.os_release = os_release
        self.probe_exit = probe_exit
        self.commands = []

    def run(self, command, stream=True):
        if "os-release" in command:
            return self.probe_exit, self.os_release, ""
        self.commands.append(command)
        return 0, "", ""


@pytest.mark.parametrize(
    "os_release, expected",
    [
        ("debian|trixie|", ("debian", "trixie")),
        ("debian|bookworm|", ("debian", "bookworm")),
        ("ubuntu|noble|debian", ("ubuntu", "noble")),
        ("ubuntu|jammy|debian", ("ubuntu", "jammy")),
        # Derivatives fall back to the base declared in ID_LIKE.
        ("raspbian|bookworm|debian", ("debian", "bookworm")),
        # get_pty=True can leave carriage returns in the output.
        ("debian|trixie|\r\n", ("debian", "trixie")),
    ],
)
def test_detects_distro_from_os_release(os_release, expected):
    assert setup.resolve_distro(FakeSSH(os_release), {}) == expected


def test_rc_pin_wins_and_skips_the_probe():
    ssh = FakeSSH("ubuntu|noble|")
    config = {"DROPLET_OS": "debian", "DROPLET_OS_CODENAME": "bookworm"}
    assert setup.resolve_distro(ssh, config) == ("debian", "bookworm")
    assert ssh.commands == []


def test_unsupported_distro_names_the_override():
    with pytest.raises(click.ClickException) as exc:
        setup.resolve_distro(FakeSSH("fedora|41|rhel"), {})
    assert "DROPLET_OS" in str(exc.value)


def test_missing_codename_is_refused_rather_than_guessed():
    with pytest.raises(click.ClickException) as exc:
        setup.resolve_distro(FakeSSH("debian||"), {})
    assert "DROPLET_OS_CODENAME" in str(exc.value)


def test_unreadable_os_release_is_refused():
    with pytest.raises(click.ClickException):
        setup.resolve_distro(FakeSSH("", probe_exit=1), {})


@pytest.mark.parametrize(
    "os_release, distro, codename",
    [("debian|trixie|", "debian", "trixie"), ("ubuntu|noble|", "ubuntu", "noble")],
)
def test_repository_matches_the_detected_distro(os_release, distro, codename):
    ssh = FakeSSH(os_release)
    setup.run(ssh, {})
    joined = "\n".join(ssh.commands)
    assert f"download.docker.com/linux/{distro} {codename} stable" in joined
    # And never the other one.
    other = "ubuntu" if distro == "debian" else "debian"
    assert f"linux/{other} " not in joined


def test_suite_existence_is_checked_before_apt_update():
    ssh = FakeSSH("debian|trixie|")
    setup.run(ssh, {})
    check = next(i for i, c in enumerate(ssh.commands) if "dists/trixie/Release" in c)
    apt = next(i for i, c in enumerate(ssh.commands) if c.startswith("apt-get update") and i > check)
    assert check < apt


def test_compose_plugin_is_installed_explicitly():
    """operationsdo speaks `docker compose`, not `docker-compose`. Relying on docker-ce's
    Recommends means an --no-install-recommends policy breaks every deploy."""
    ssh = FakeSSH("debian|trixie|")
    setup.run(ssh, {})
    joined = "\n".join(ssh.commands)
    assert "docker-compose-plugin" in joined
    assert "docker compose version" in joined


def test_gnupg_is_installed_before_the_dearmor():
    """A minimal Debian image has no gpg; Ubuntu's cloud image does."""
    ssh = FakeSSH("debian|trixie|")
    setup.run(ssh, {})
    gnupg = next(i for i, c in enumerate(ssh.commands) if "gnupg" in c)
    dearmor = next(i for i, c in enumerate(ssh.commands) if "dearmor" in c)
    assert gnupg < dearmor


def test_distro_keys_are_local_only():
    assert "DROPLET_OS" in LOCAL_ONLY_KEYS
    assert "DROPLET_OS_CODENAME" in LOCAL_ONLY_KEYS
    env = flatten_to_env({"DROPLET_OS": "debian", "SQLALCHEMY_DATABASE_URI": "keep://me"})
    assert "DROPLET_OS" not in env
    assert "keep://me" in env
