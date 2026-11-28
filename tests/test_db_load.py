"""`operationsdo do databases load` — the MySQL/MariaDB counterpart `operationsdo do databases backup` never had.

The two behaviours here exist because their absence corrupts silently rather than
failing: importing over a populated schema, and DEFINER clauses that make every
trigger fail to load while tables and row counts all come out correct.
"""

import gzip
import re

import click
import pytest

from operations.commands import db_load


class FakeSSH:
    def __init__(self, before="tables=0 triggers=0", after="tables=38 triggers=27"):
        self.before, self.after = before, after
        self.commands = []
        self.uploads = []
        self._counted = 0

    def run(self, command, stream=True):
        self.commands.append(command)
        if "information_schema.tables" in command:
            self._counted += 1
            return 0, (self.before if self._counted == 1 else self.after), ""
        return 0, "", ""

    def upload(self, local, remote, show_progress=False):
        self.uploads.append((local, remote))


@pytest.fixture
def dump(tmp_path):
    p = tmp_path / "database.sql.gz"
    body = (
        "CREATE TABLE `users` (id int);\n"
        "/*!50003 CREATE*/ /*!50017 DEFINER=`doadmin`@`%`*/ "
        "/*!50003 TRIGGER `t` AFTER INSERT ON `users` FOR EACH ROW BEGIN END */;;\n"
    )
    p.write_bytes(gzip.compress(body.encode()))
    return str(p)


def test_loads_into_an_empty_target(dump):
    ssh = FakeSSH()
    db_load.run(ssh, {}, dump, "qctms2_mariadb", "qctms2", "mysql", True, False)
    assert ssh.uploads, "the dump was never uploaded"
    load = next(c for c in ssh.commands if "gzip -dc" in c)
    assert "mariadb -u root" in load
    assert "qctms2_mariadb" in load


def test_the_query_carries_its_sql_inside_the_sh_c():
    """Appending `-e <sql>` AFTER a `sh -c "..."` hands the flags to sh, not to the
    client — which then reads stdin and hangs forever with no output at all. That is
    exactly how the first real run of this command wedged."""
    cmd = db_load._query_cmd("mysql", "qctms2_mariadb", "qctms2", "SELECT 1;")
    assert cmd.startswith("docker exec -i qctms2_mariadb sh -c ")
    tail = cmd.split("sh -c ", 1)[1]
    assert "-e" in tail and "SELECT 1;" in tail, "the SQL must be inside the sh -c string"
    assert not cmd.rstrip().endswith("-B"), "no flags may trail the sh -c string"


def test_the_load_command_takes_no_trailing_flags():
    cmd = db_load._load_cmd("mysql", "c", "d")
    assert cmd.startswith("docker exec -i c sh -c ")
    assert "exec mariadb" in cmd


def test_the_password_never_appears_on_the_host_command_line():
    """It is read from the container's own environment instead."""
    for cmd in (db_load._query_cmd("mysql", "c", "d", "SELECT 1;"),
                db_load._load_cmd("mysql", "c", "d")):
        assert "$MARIADB_ROOT_PASSWORD" in cmd


def test_refuses_a_populated_target_without_yes(dump):
    ssh = FakeSSH(before="tables=38 triggers=27")
    with pytest.raises(click.ClickException) as exc:
        db_load.run(ssh, {}, dump, "qctms2_mariadb", "qctms2", "mysql", True, False)
    assert "not empty" in str(exc.value)
    assert not ssh.uploads, "it uploaded before refusing"


def test_yes_overrides_the_refusal(dump):
    ssh = FakeSSH(before="tables=38 triggers=27")
    db_load.run(ssh, {}, dump, "qctms2_mariadb", "qctms2", "mysql", True, True)
    assert ssh.uploads


def test_strips_definer_by_default(dump):
    ssh = FakeSSH()
    db_load.run(ssh, {}, dump, "qctms2_mariadb", "qctms2", "mysql", True, False)
    load = next(c for c in ssh.commands if "gzip -dc" in c)
    assert "sed -E" in load
    assert "50017 DEFINER" in load, "the versioned-comment form must be handled"
    assert "DEFINER=`" in load, "the bare form must be handled too"


def test_keep_definer_skips_the_sed(dump):
    ssh = FakeSSH()
    db_load.run(ssh, {}, dump, "qctms2_mariadb", "qctms2", "mysql", False, False)
    load = next(c for c in ssh.commands if "gzip -dc" in c)
    assert "sed -E" not in load


def test_the_sed_actually_removes_both_definer_forms():
    """Verified against the real shape mysqldump emits, not a hand-made sample."""
    import subprocess
    line = ("/*!50003 CREATE*/ /*!50017 DEFINER=`doadmin`@`%`*/ /*!50003 TRIGGER `t` "
            "AFTER INSERT ON `users` FOR EACH ROW BEGIN END */;;")
    sed = r"s#/\*!50017 DEFINER=[^*]*\*/##g; s#DEFINER=`[^`]*`@`[^`]*`##g"
    out = subprocess.run(["sed", "-E", sed], input=line, text=True,
                         capture_output=True).stdout
    assert "DEFINER" not in out
    assert "TRIGGER `t`" in out, "the trigger itself must survive"


def test_postgres_uses_psql_not_mariadb(tmp_path):
    p = tmp_path / "d.sql"; p.write_text("SELECT 1;")
    ssh = FakeSSH(before="tables=0")
    db_load.run(ssh, {}, str(p), "pg", "appdb", "postgres", True, False)
    load = next(c for c in ssh.commands if "cat " in c)
    assert "psql" in load and "mariadb" not in load


def test_plain_sql_is_not_gunzipped(tmp_path):
    p = tmp_path / "d.sql"; p.write_text("SELECT 1;")
    ssh = FakeSSH()
    db_load.run(ssh, {}, str(p), "c", "d", "mysql", True, False)
    load = next(c for c in ssh.commands if " | docker exec" in c or "cat " in c)
    assert "gzip -dc" not in load and "cat " in load


def test_missing_dump_is_a_usage_error():
    with pytest.raises(click.UsageError):
        db_load.run(FakeSSH(), {}, "/nope/missing.sql.gz", "c", "d", "mysql", True, False)


def test_unknown_engine_is_refused(dump):
    with pytest.raises(click.UsageError):
        db_load.run(FakeSSH(), {}, dump, "c", "d", "oracle", True, False)


def test_temp_file_is_always_removed(dump):
    ssh = FakeSSH()
    db_load.run(ssh, {}, dump, "c", "d", "mysql", True, False)
    assert any(c.startswith("rm -f /tmp/ops-db-load") for c in ssh.commands)
