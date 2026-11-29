"""`operationsdo doctor` — the machine check: what is installed, and the install line for THIS OS.

Nothing here runs a real program or touches the network: `shutil.which`, `subprocess.run`, the release
lookup and /etc/os-release are all faked.
"""

import subprocess

import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import doctor

MANJARO = 'NAME="Manjaro Linux"\nID="manjaro"\nID_LIKE="arch"\n'
UBUNTU = 'NAME="Ubuntu"\nID=ubuntu\nID_LIKE=debian\n'
FEDORA = 'NAME="Fedora Linux"\nID=fedora\n'
ALPINE = 'NAME="Alpine Linux"\nID=alpine\n'


@pytest.mark.parametrize("os_release, family", [
    (MANJARO, "arch"), ('ID=arch\n', "arch"), ('ID=endeavouros\nID_LIKE=arch\n', "arch"),
    (UBUNTU, "debian"), ('ID=linuxmint\nID_LIKE="ubuntu debian"\n', "debian"),
    (FEDORA, "fedora"), (ALPINE, "linux"),
])
def test_os_family_from_os_release(tmp_path, os_release, family):
    path = tmp_path / "os-release"
    path.write_text(os_release)
    assert doctor.os_family(path, system_platform="linux") == family


def test_os_family_macos_and_no_os_release(tmp_path):
    assert doctor.os_family(tmp_path / "missing", system_platform="darwin") == "macos"
    assert doctor.os_family(tmp_path / "missing", system_platform="linux") == "linux"


@pytest.mark.parametrize("tool, family, expected", [
    ("docker", "arch", "sudo pacman -S --needed docker docker-compose docker-buildx"),
    ("git", "arch", "sudo pacman -S --needed git"),
    ("git", "macos", "brew install git"),
    ("buildx", "debian", "sudo apt install docker-buildx-plugin"),
    ("docker-daemon", "arch", "sudo systemctl enable --now docker"),
    ("docker-daemon", "macos", "start Docker Desktop"),
    ("pg", "arch", "sudo pacman -S --needed postgresql-libs"),
    ("pg", "macos", "brew install libpq"),
    ("claude", "arch", "curl -fsSL https://claude.ai/install.sh | bash"),
    ("docker", "linux", "https://docs.docker.com/engine/install/"),
])
def test_install_hint_is_for_this_os(tool, family, expected):
    assert doctor.install_hint(tool, family).startswith(expected)


class Machine:
    """A fake machine: which programs exist and what `subprocess.run` answers for each command."""

    def __init__(self, programs, answers=None):
        self.programs = set(programs)
        self.answers = answers or {}

    def which(self, name):
        return f"/usr/bin/{name}" if name in self.programs else None

    def run(self, command, capture_output=True, text=True, timeout=None):
        if command[0] not in self.programs:
            raise FileNotFoundError(command[0])
        code, output = self.answers.get(" ".join(command[:2]), (0, f"{command[0]} 1.0"))
        return subprocess.CompletedProcess(command, code, stdout=output, stderr="")


@pytest.fixture
def machine(monkeypatch, tmp_path):
    def install(programs, answers=None, family="arch"):
        fake = Machine(programs, answers)
        monkeypatch.setattr(doctor.shutil, "which", fake.which)
        monkeypatch.setattr(doctor.subprocess, "run", fake.run)
        monkeypatch.setattr(doctor, "find_pg_tool", lambda name: fake.which(name))
        monkeypatch.setattr(doctor, "os_family", lambda: family)
        monkeypatch.setattr(doctor, "latest_release", lambda: "v0.46.0")
        monkeypatch.setattr(doctor, "installed_version", lambda: "0.46.0")
        monkeypatch.delenv("DIGITALOCEAN_ACCESS_TOKEN", raising=False)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
        monkeypatch.setenv("OPERATIONSDO_NO_UPDATE_CHECK", "1")
        monkeypatch.chdir(tmp_path)  # no .operationsdorc here
        return fake
    return install


EVERYTHING = ["operationsdo", "git", "ssh", "docker", "psql", "pg_dump", "claude"]


def test_everything_installed_exits_zero_with_no_warnings(machine):
    machine(EVERYTHING)
    result = CliRunner().invoke(cli, ["doctor", "--offline"])
    assert result.exit_code == 0, result.output
    assert "0 failed, 0 warnings" in result.output
    assert "→" not in result.output


def test_missing_git_fails_with_the_pacman_line_on_manjaro(machine):
    machine([p for p in EVERYTHING if p != "git"])
    result = CliRunner().invoke(cli, ["doctor", "--offline"])
    assert result.exit_code == 1
    assert "→ sudo pacman -S --needed git" in result.output


def test_missing_docker_and_claude_only_warn(machine):
    machine([p for p in EVERYTHING if p not in ("docker", "claude")])
    result = CliRunner().invoke(cli, ["doctor", "--offline"])
    assert result.exit_code == 0, result.output
    assert "→ sudo pacman -S --needed docker docker-compose docker-buildx" in result.output
    assert "→ curl -fsSL https://claude.ai/install.sh | bash" in result.output
    assert "0 failed, 2 warnings" in result.output
    assert CliRunner().invoke(cli, ["doctor", "--offline", "--strict"]).exit_code == 1


def test_macos_gets_brew_and_docker_desktop_hints(machine):
    machine([p for p in EVERYTHING if p not in ("docker", "git")], family="macos")
    output = CliRunner().invoke(cli, ["doctor", "--offline"]).output
    assert "→ brew install git" in output
    assert "→ install Docker Desktop" in output
    assert "pacman" not in output


def test_docker_daemon_permission_denied_says_docker_group(machine):
    machine(EVERYTHING, answers={"docker info": (1, "permission denied while trying to connect to the docker API")})
    output = CliRunner().invoke(cli, ["doctor", "--offline"]).output
    assert "→ sudo usermod -aG docker $USER" in output


def test_docker_daemon_down_says_start_it(machine):
    machine(EVERYTHING, answers={"docker info": (1, "Cannot connect to the Docker daemon")})
    output = CliRunner().invoke(cli, ["doctor", "--offline"]).output
    assert "→ sudo systemctl enable --now docker" in output


def test_missing_buildx_plugin_warns(machine):
    machine(EVERYTHING, answers={"docker buildx": (1, "unknown command: docker buildx")})
    output = CliRunner().invoke(cli, ["doctor", "--offline"]).output
    assert "→ sudo pacman -S --needed docker-buildx" in output


def test_digitalocean_token_is_never_printed(machine, monkeypatch):
    machine(EVERYTHING)
    monkeypatch.setenv("DIGITALOCEAN_ACCESS_TOKEN", "dop_v1_" + "ab" * 32)
    output = CliRunner().invoke(cli, ["doctor", "--offline"]).output
    assert "found in $DIGITALOCEAN_ACCESS_TOKEN" in output
    assert "dop_v1_" not in output


def test_newer_release_warns_and_names_update(machine, monkeypatch):
    machine(EVERYTHING)
    monkeypatch.setattr(doctor, "installed_version", lambda: "0.45.1")
    result = CliRunner().invoke(cli, ["doctor"])
    assert "0.45.1, v0.46.0 is available" in result.output
    assert "→ operationsdo update" in result.output
    assert result.exit_code == 0


def test_offline_does_not_look_up_releases(machine, monkeypatch):
    machine(EVERYTHING)

    def no_network():
        raise AssertionError("--offline must not list releases")
    monkeypatch.setattr(doctor, "latest_release", no_network)
    assert CliRunner().invoke(cli, ["doctor", "--offline"]).exit_code == 0


def test_operations_api_scope_refusal_still_counts_as_reachable(monkeypatch):
    from operationsdo_sdk.errors import OperationsAuthError

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def health(self):
            raise OperationsAuthError("Insufficient scope", status_code=403)
    monkeypatch.setattr("operationsdo_sdk.OperationsdoApiClient", Client)
    config = {"OPERATIONS_API_URL": "https://ops.example.com", "OPERATIONS_API_KEY": "k"}
    assert doctor.check_operations_api(config, offline=False)["level"] == doctor.OK


def test_operations_api_bad_key_warns(monkeypatch):
    from operationsdo_sdk.errors import OperationsAuthError

    class Client:
        def __init__(self, *args, **kwargs):
            pass

        def health(self):
            raise OperationsAuthError("Invalid API key", status_code=401)
    monkeypatch.setattr("operationsdo_sdk.OperationsdoApiClient", Client)
    config = {"OPERATIONS_API_URL": "https://ops.example.com", "OPERATIONS_API_KEY": "k"}
    check = doctor.check_operations_api(config, offline=False)
    assert check["level"] == doctor.WARN
    assert "k" not in check["detail"].split()
