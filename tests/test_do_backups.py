"""`operationsdo do backups` — scheduled backups through operations.do. A fake SDK: no network."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import do_backups


class FakeBackups:
    def __init__(self):
        self.endpoints, self.job_list, self.calls = [], [], []

    def destinations(self):
        return self.endpoints

    def add_destination(self, body):
        self.calls.append(("add", body))
        self.endpoints.append({"id": "ep1", "name": body["name"], "provider": "spaces"})
        return {"id": "ep1"}

    def test_destination(self, endpoint_id):
        return {"ok": True, "message": "wrote and deleted a probe"}

    def jobs(self):
        return self.job_list

    def create_job(self, body):
        self.calls.append(("job", body))
        return {"id": "job1", "destinations": len(body["storage_endpoint_ids"])}

    def run(self, job_id):
        self.calls.append(("run", job_id))
        return {"message": "Backup queued"}

    def history(self, job_id=None, limit=20):
        return [{"started_at": "2026-12-06T01:00:00", "status": "success", "database_name": "shopappdb",
                 "copies": [{"endpoint_name": "shopapp-db-backups", "status": "success", "size_bytes": 2_900_000}]}]


@pytest.fixture
def fake(monkeypatch):
    backups = FakeBackups()
    monkeypatch.setattr(do_backups, "_backups", lambda ctx, token: backups)
    return backups


@pytest.fixture
def rc(tmp_path):
    p = tmp_path / "shopapp.operationsdorc"
    p.write_text("[DEFAULT]\nSPACES_ACCESS_KEY_BACKUPS = DO00ACCESS\nSPACES_SECRET_KEY_BACKUPS = s3cr3t-value\n")
    return p


def test_add_spaces_sends_the_rc_key_pair_and_never_prints_the_secret(fake, rc):
    out = CliRunner().invoke(cli, ["do", "backups", "add-spaces", "shopapp-db-backups", "--bucket",
                                   "shopapp-db-backups", "--region", "ams3", "--from-rc", str(rc)])
    assert out.exit_code == 0, out.output
    body = fake.calls[0][1]
    assert (body["provider"], body["endpoint_url"]) == ("spaces", "https://ams3.digitaloceanspaces.com")
    assert (body["access_key_id"], body["secret_access_key"]) == ("DO00ACCESS", "s3cr3t-value")
    assert "s3cr3t-value" not in out.output and "test write" in out.output


def test_add_spaces_is_find_or_create(fake, rc):
    fake.endpoints.append({"id": "ep0", "name": "shopapp-db-backups"})
    out = CliRunner().invoke(cli, ["do", "backups", "add-spaces", "shopapp-db-backups", "--bucket", "b",
                                   "--from-rc", str(rc)])
    assert out.exit_code == 0 and fake.calls == [] and "exists" in out.output


def test_add_spaces_refuses_an_rc_without_the_key(fake, tmp_path):
    p = tmp_path / "x.rc"
    p.write_text("[DEFAULT]\n")
    out = CliRunner().invoke(cli, ["do", "backups", "add-spaces", "n", "--bucket", "b", "--from-rc", str(p)])
    assert out.exit_code != 0 and "SPACES_ACCESS_KEY_BACKUPS is not set" in out.output


def test_schedule_names_the_cluster_and_the_destination(fake):
    fake.endpoints.append({"id": "ep1", "name": "shopapp-db-backups"})
    out = CliRunner().invoke(cli, ["do", "backups", "schedule", "shopappprod", "--db", "shopappdb",
                                   "--to", "shopapp-db-backups"])
    assert out.exit_code == 0, out.output
    body = fake.calls[0][1]
    assert body["database_id"] == "shopappprod" and body["storage_endpoint_ids"] == ["ep1"]
    assert (body["schedule_interval"], body["retention_daily"], body["retention_weekly"],
            body["retention_monthly"]) == ("24h", 7, 4, 3)


def test_schedule_is_find_or_create(fake):
    fake.endpoints.append({"id": "ep1", "name": "shopapp-db-backups"})
    fake.job_list.append({"id": "job0", "cluster_name": "shopappprod", "database_name": "shopappdb",
                          "storage_endpoint_id": "ep1", "schedule_interval": "24h"})
    out = CliRunner().invoke(cli, ["do", "backups", "schedule", "shopappprod", "--db", "shopappdb",
                                   "--to", "shopapp-db-backups"])
    assert out.exit_code == 0 and fake.calls == [] and "exists" in out.output


def test_run_and_history(fake):
    assert "queued" in CliRunner().invoke(cli, ["do", "backups", "run", "job1"]).output
    out = CliRunner().invoke(cli, ["do", "backups", "history"]).output
    assert "success" in out and "2.9 MB" in out and "shopapp-db-backups:success" in out
