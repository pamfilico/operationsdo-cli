"""install-master on a host where Docker already created the key path as a DIRECTORY.

A compose file that bind-mounts /etc/operationsdo/master.key before any key was installed makes Docker create
that SOURCE as an empty directory. `cat > dir` then fails, the old code reported "wrote", and the app 500ed on
every encrypted write ("Is a directory: /run/secrets/master.key") — seen on a production droplet, 2026-11-29.
"""

from click.testing import CliRunner

from operations.commands import crypto_keys

CONFIG = {"DROPLET_IP": "203.0.113.7", "DROPLET_USER": "root"}


class FakeSSH:
    def __init__(self, kind: str, write_code: int = 0):
        self.kind, self.write_code, self.commands = kind, write_code, []

    def run(self, cmd, stream=False):
        self.commands.append(cmd)
        if cmd.startswith("if [ -d "):
            return 0, self.kind + "\n", ""
        if cmd.startswith("cat > "):
            return self.write_code, "", "cat: /etc/operationsdo/master.key: Is a directory" if self.write_code else ""
        if "docker exec" in cmd and "id -u" in cmd:
            return 0, "10001\n", ""
        if "docker exec" in cmd:
            return 0, "v1", ""
        return 0, "", ""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _run(monkeypatch, ssh):
    monkeypatch.setattr("operations.cli._open_ssh", lambda *a, **k: ssh)
    monkeypatch.setattr("operations.cli._require_config", lambda ctx: CONFIG)
    return CliRunner().invoke(crypto_keys.crypto_group, ["install-master", "--key", "v1:abc", "--container", "app_backend",
                                                         "--yes", "--skip-preflight"],
                              obj={"config": CONFIG, "dry_run": False, "verbose": False}, catch_exceptions=False)


def test_an_empty_docker_directory_is_replaced_and_recreate_is_asked_for(monkeypatch):
    ssh = FakeSSH("empty")
    r = _run(monkeypatch, ssh)
    assert r.exit_code == 0, r.output
    rm = next(i for i, c in enumerate(ssh.commands) if c.startswith("rmdir "))
    write = next(i for i, c in enumerate(ssh.commands) if c.startswith("cat > "))
    assert rm < write
    assert "Recreate them" in r.output and "was an empty directory" in r.output


def test_a_non_empty_directory_is_refused_and_nothing_is_written(monkeypatch):
    ssh = FakeSSH("full")
    r = _run(monkeypatch, ssh)
    assert r.exit_code == 1 and "non-empty DIRECTORY" in r.output
    assert not any(c.startswith(("rmdir ", "cat > ")) for c in ssh.commands)


def test_a_failed_write_is_an_error_not_a_success(monkeypatch):
    ssh = FakeSSH("none", write_code=1)
    r = _run(monkeypatch, ssh)
    assert r.exit_code == 1 and "Could not write" in r.output and "wrote /etc" not in r.output
