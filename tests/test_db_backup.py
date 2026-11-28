"""Tests for `operationsdo do databases backup` — local dumps and restore verification.

The pieces worth pinning down here are the ones that fail *silently* in
production: a connection resolved against a pooler instead of the database, a
dump taken with a client too old to read the server, and a restore diagnostic
that is noise being reported as data loss.
"""

import json
from pathlib import Path

import click
import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import db_backup


class FakeClient:
    """Stands in for the DigitalOcean API with one Postgres cluster."""

    def __init__(self, clusters=None, users=None):
        self.clusters = clusters if clusters is not None else [
            {
                "id": "cluster-1",
                "name": "pgcluster1",
                "engine": "pg",
                "semantic_version": "16.15",
                "db_names": ["defaultdb", "leadsprod", "crawlerappprod"],
                "connection": {
                    "host": "db.example.com",
                    "port": 25060,
                    "user": "doadmin",
                    "database": "defaultdb",
                    "ssl": True,
                },
            }
        ]
        self.users = users if users is not None else [
            {"name": "doadmin", "password": "s3cret"},
            {"name": "adsapp_core", "password": "other"},
        ]

    def paginate(self, path, key, params=None):
        return self.clusters if key == "databases" else []

    def get(self, path, params=None):
        if path.endswith("/users"):
            return {"users": self.users}
        return {}


# ── connection resolution ───────────────────────────────────────────────────


def test_uri_source_keeps_the_password_out_of_the_uri():
    source = db_backup.source_from_uri(
        "postgresql://bob:hunter2@localhost:5432/mydb?sslmode=disable"
    )
    assert source.user == "bob"
    assert source.database == "mydb"
    assert source.password == "hunter2"
    # The URI is what ends up in argv, so the password must not be in it.
    assert "hunter2" not in source.uri
    assert source.env()["PGPASSWORD"] == "hunter2"


def test_uri_source_percent_decodes_credentials():
    source = db_backup.source_from_uri(
        "postgresql://us%40er:p%40ss@localhost:5432/mydb"
    )
    assert source.user == "us@er"
    assert source.password == "p@ss"


def test_uri_source_rejects_a_non_postgres_uri():
    with pytest.raises(click.ClickException):
        db_backup.source_from_uri("mysql://root@localhost/db")


def test_uri_source_rejects_a_uri_with_no_database():
    with pytest.raises(click.ClickException):
        db_backup.source_from_uri("postgresql://bob@localhost:5432/")


def test_cluster_source_resolves_credentials_from_the_api():
    source = db_backup.source_from_cluster(FakeClient(), "pgcluster1", "leadsprod", None)
    assert source.host == "db.example.com"
    assert source.port == 25060          # the direct port, never the pool
    assert source.user == "doadmin"
    assert source.password == "s3cret"
    assert source.database == "leadsprod"
    assert source.sslmode == "require"
    assert source.server_major == 16


def test_cluster_source_names_the_databases_that_do_exist():
    with pytest.raises(click.ClickException) as excinfo:
        db_backup.source_from_cluster(FakeClient(), "pgcluster1", "nosuchdb", None)
    message = str(excinfo.value)
    assert "nosuchdb" in message
    assert "leadsprod" in message         # tells you what you could have said


def test_cluster_source_refuses_a_non_postgres_cluster():
    client = FakeClient(clusters=[{"id": "m", "name": "mysqlbox", "engine": "mysql"}])
    with pytest.raises(click.ClickException) as excinfo:
        db_backup.source_from_cluster(client, "mysqlbox", None, None)
    assert "PostgreSQL" in str(excinfo.value)


def test_cluster_source_explains_a_token_without_credential_scope():
    client = FakeClient(users=[{"name": "doadmin", "password": ""}])
    with pytest.raises(click.ClickException) as excinfo:
        db_backup.source_from_cluster(client, "pgcluster1", None, None)
    assert "view_credentials" in str(excinfo.value)


def test_unknown_cluster_points_at_db_list():
    with pytest.raises(click.ClickException) as excinfo:
        db_backup.source_from_cluster(FakeClient(), "nope", None, None)
    assert "operationsdo do databases list" in str(excinfo.value)


# ── the pooler trap ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "uri",
    [
        "postgresql://u:p@db.example.com:25061/leadsprod",   # pool port
        "postgresql://u:p@db.example.com:25060/leads-pool",  # pool database
    ],
)
def test_a_pooled_connection_is_called_out(uri, capsys):
    """pg_dump through PgBouncer fails in a way that reads like a network fault."""
    db_backup.warn_if_pooled(db_backup.source_from_uri(uri))
    assert "POOL" in capsys.readouterr().err


def test_a_direct_connection_says_nothing(capsys):
    db_backup.warn_if_pooled(
        db_backup.source_from_uri("postgresql://u:p@db.example.com:25060/leadsprod")
    )
    assert capsys.readouterr().err == ""


# ── restore diagnostics ─────────────────────────────────────────────────────


def test_a_newer_clients_guc_is_not_treated_as_data_loss():
    line = ('pg_restore: error: could not execute query: ERROR:  unrecognized '
            'configuration parameter "transaction_timeout"')
    assert db_backup._is_benign(line)


def test_a_missing_table_is_not_benign():
    assert not db_backup._is_benign(
        'pg_restore: error: could not execute query: ERROR:  relation "lead" does not exist'
    )


# ── paths and naming ────────────────────────────────────────────────────────


def test_run_directory_is_cluster_then_database_then_timestamp(tmp_path):
    source = db_backup.source_from_uri("postgresql://u:p@host:5432/leadsprod")
    source.cluster = "pgcluster1"
    run = db_backup._run_dir(tmp_path, source, "2026-09-05T14-28-20Z")
    assert run == tmp_path / "pgcluster1" / "leadsprod" / "2026-09-05T14-28-20Z"


def test_names_that_would_escape_the_backup_root_are_flattened():
    assert db_backup._safe("../../etc") == ".._.._etc"
    assert db_backup._safe("leads/prod") == "leads_prod"


def test_pruning_keeps_the_newest_runs(tmp_path):
    for stamp in ("2026-01-01T00-00-00Z", "2026-02-01T00-00-00Z", "2026-03-01T00-00-00Z"):
        run = tmp_path / stamp
        run.mkdir()
        (run / "manifest.json").write_text("{}")
    removed = db_backup._prune(tmp_path, keep=2)
    assert [p.name for p in removed] == ["2026-01-01T00-00-00Z"]
    assert sorted(p.name for p in tmp_path.iterdir()) == [
        "2026-02-01T00-00-00Z", "2026-03-01T00-00-00Z",
    ]


def test_pruning_ignores_a_directory_that_is_not_a_finished_run(tmp_path):
    """A run still being written has no manifest, and must not be counted or deleted."""
    finished = tmp_path / "2026-02-01T00-00-00Z"
    finished.mkdir()
    (finished / "manifest.json").write_text("{}")
    in_progress = tmp_path / "2026-03-01T00-00-00Z"
    in_progress.mkdir()

    db_backup._prune(tmp_path, keep=1)
    assert in_progress.exists()
    assert finished.exists()


# ── listing ─────────────────────────────────────────────────────────────────


def test_backups_listing_reports_verification_state(tmp_path):
    run = tmp_path / "pgcluster1" / "leadsprod" / "2026-09-05T14-28-20Z"
    run.mkdir(parents=True)
    (run / "manifest.json").write_text(json.dumps({
        "started_at": "2026-09-05T14:28:20+00:00",
        "source": {"cluster": "pgcluster1", "database": "leadsprod"},
        "files": [{"name": "leadsprod.dump", "bytes": 188_000_000}],
        "source_inventory": {"tables": {"public.lead": 10, "public.client": 2}},
    }))
    (run / "verify.json").write_text(json.dumps({"ok": True}))

    result = CliRunner().invoke(cli, ["db", "backups", "--out", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert "leadsprod" in result.output
    assert "179.3 MB" in result.output
    assert "yes" in result.output          # verified


def test_backups_listing_is_calm_when_there_is_nothing(tmp_path):
    result = CliRunner().invoke(cli, ["db", "backups", "--out", str(tmp_path / "none")])
    assert result.exit_code == 0
    assert "operationsdo do databases backup" in result.output


def test_backup_requires_a_target():
    result = CliRunner().invoke(cli, ["db", "backup"])
    assert result.exit_code != 0
    assert "--uri" in result.output


def test_backup_refuses_both_a_cluster_and_a_uri():
    result = CliRunner().invoke(
        cli, ["db", "backup", "pgcluster1", "--uri", "postgresql://u@h/d"]
    )
    assert result.exit_code != 0
    assert "not both" in result.output


# ── verification input handling ─────────────────────────────────────────────


def test_restore_check_rejects_a_directory_that_is_not_a_run(tmp_path):
    result = CliRunner().invoke(cli, ["db", "restore-check", str(tmp_path)])
    assert result.exit_code != 0
    assert "manifest.json" in result.output


def test_tool_discovery_finds_a_binary_on_path(monkeypatch, tmp_path):
    fake = tmp_path / "pg_dump"
    fake.write_text("#!/bin/sh\n")
    fake.chmod(0o755)
    monkeypatch.setenv("PATH", str(tmp_path))
    assert db_backup.find_pg_tool("pg_dump") == str(fake)


def test_missing_client_tools_explain_the_install(monkeypatch):
    monkeypatch.setattr(db_backup, "find_pg_tool", lambda name: None)
    with pytest.raises(click.ClickException) as excinfo:
        db_backup.require_pg_tool("pg_dump")
    assert "brew install libpq" in str(excinfo.value)


# ── which encryption keys does a backup need? ────────────────────────────────
#
# A dump older than the keyring is unrestorable, and without this record the only
# way to find out is to try every key you still have. Rotating weekly makes that
# a real question rather than a theoretical one: after a year there are ~52 keys
# and a six-month-old dump names exactly one of them.

def test_scan_finds_the_key_versions_in_a_dump(tmp_path):
    dump = tmp_path / "app.sql"
    dump.write_text(
        "COPY public.connector_credentials (id, subscription_key_encrypted) FROM stdin;\n"
        "1\tv1$gAAAAABo" + "A" * 60 + "\n"
        "2\tv1$gAAAAABo" + "B" * 60 + "\n"
        "3\tv2$gAAAAABo" + "C" * 60 + "\n"
        "\\.\n"
    )
    assert db_backup.scan_key_versions(dump) == {"v1": 2, "v2": 1}


def test_scan_ignores_things_that_are_not_envelopes(tmp_path):
    """A `$` in ordinary data must not be read as a key version."""
    dump = tmp_path / "app.sql"
    dump.write_text("INSERT INTO t VALUES ('price$100', 'v1$short', 'plain text');\n")
    assert db_backup.scan_key_versions(dump) == {}


def test_manifest_records_the_keys_a_restore_will_need(tmp_path):
    dump = tmp_path / "app.sql"
    dump.write_text("x\tv3$gAAAAABo" + "D" * 60 + "\n")
    record = db_backup.encryption_record(
        [{"name": "app.sql", "format": "plain"}], tmp_path)
    assert record["scanned"] is True
    assert record["key_versions"] == {"v3": 1}
    assert "REQUIRES" in record["note"]


def test_a_custom_only_backup_says_it_could_not_look(tmp_path):
    """"No encrypted values" and "could not look" must never be confused when the
    question is whether a key is safe to destroy."""
    record = db_backup.encryption_record(
        [{"name": "app.dump", "format": "custom"}], tmp_path)
    assert record["scanned"] is False
    assert record["key_versions"] == {}
    assert "--format both" in record["reason"]
