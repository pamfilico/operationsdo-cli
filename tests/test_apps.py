"""Tests for `operationsdo do apps` — the App Platform (doctl replacement) commands."""

import json

from click.testing import CliRunner

from operations.cli import cli
from operations.commands import apps as apps_cmd
from operations.commands.apps import _collect_envs, _iter_components

SPEC = {
    "name": "demo-prod",
    "domains": [
        {"domain": "demo.co", "type": "PRIMARY", "zone": "demo.co"},
        {"domain": "old.example", "type": "ALIAS", "zone": "example"},
    ],
    "envs": [{"key": "NEXTAUTH_URL", "value": "https://demo.co"}],
    "services": [
        {"name": "web", "envs": [
            {"key": "SECRET_KEY", "value": "s3cr3t"},
            {"key": "ENCRYPTED", "value": "EV[1:abc:def]", "type": "SECRET"},
        ]},
    ],
    "workers": [
        {"name": "queue", "envs": [{"key": "SECRET_KEY", "value": "DIFFERENT"}]},
    ],
}


class FakeClient:
    """Stands in for DigitalOceanClient; records writes so tests can assert on them."""

    def __init__(self, spec=None):
        self.spec = json.loads(json.dumps(spec if spec is not None else SPEC))
        self.puts = []
        self.deletes = []

    def get(self, path, params=None):
        return {"app": {"id": "app-1", "spec": self.spec, "default_ingress": "https://x.app"}}

    def put(self, path, body=None):
        self.puts.append((path, body))
        return {"app": {"spec": body["spec"]}}

    def delete(self, path):
        self.deletes.append(path)
        return {}

    def paginate(self, path, key, params=None):
        return [{"id": "app-1", "spec": self.spec, "default_ingress": "https://x.app"}]


def _patch(monkeypatch, client):
    monkeypatch.setattr(apps_cmd, "client_from_ctx", lambda ctx: client)


# ── spec traversal ──────────────────────────────────────────────────────────────
def test_iter_components_covers_services_and_workers():
    kinds = {kind for kind, _, _ in _iter_components(SPEC)}
    assert kinds == {"services", "workers"}


def test_collect_envs_tags_each_source():
    sources = {src for src, _, _ in _collect_envs(SPEC)}
    assert sources == {"app", "services/web", "workers/queue"}


def test_collect_envs_finds_every_var():
    keys = [k for _, k, _ in _collect_envs(SPEC)]
    assert keys.count("SECRET_KEY") == 2  # one per component, not deduped here
    assert "NEXTAUTH_URL" in keys


# ── operationsdo do apps env ────────────────────────────────────────────────────────────────
def test_env_rc_format_emits_pasteable_block(monkeypatch):
    _patch(monkeypatch, FakeClient())
    res = CliRunner().invoke(cli, ["apps", "env", "app-1", "--format", "rc"])
    assert res.exit_code == 0
    assert "NEXTAUTH_URL=https://demo.co" in res.output
    assert "# Paste into the [production] section" in res.output


def test_env_flags_encrypted_values_rather_than_emitting_them(monkeypatch):
    _patch(monkeypatch, FakeClient())
    res = CliRunner().invoke(cli, ["apps", "env", "app-1"])
    assert "# ENCRYPTED=<ENCRYPTED" in res.output
    assert "EV[1:abc:def]" not in res.output


def test_env_keeps_first_value_and_warns_on_conflict(monkeypatch):
    _patch(monkeypatch, FakeClient())
    res = CliRunner().invoke(cli, ["apps", "env", "app-1"])
    assert "SECRET_KEY=s3cr3t" in res.output          # first wins
    assert "SECRET_KEY=DIFFERENT" not in res.output
    assert "components disagree on SECRET_KEY" in res.output


def test_env_component_filter(monkeypatch):
    _patch(monkeypatch, FakeClient())
    res = CliRunner().invoke(cli, ["apps", "env", "app-1", "--component", "queue"])
    assert "SECRET_KEY=DIFFERENT" in res.output
    assert "NEXTAUTH_URL" not in res.output


def test_env_table_shows_source(monkeypatch):
    _patch(monkeypatch, FakeClient())
    res = CliRunner().invoke(cli, ["apps", "env", "app-1", "--format", "table"])
    assert "services/web" in res.output and "workers/queue" in res.output


# ── operationsdo do apps domains / find-domain ──────────────────────────────────────────────
def test_domains_lists_entries(monkeypatch):
    _patch(monkeypatch, FakeClient())
    res = CliRunner().invoke(cli, ["apps", "domains", "app-1"])
    assert "demo.co" in res.output and "PRIMARY" in res.output


def test_domains_reports_none(monkeypatch):
    _patch(monkeypatch, FakeClient({"name": "x"}))
    res = CliRunner().invoke(cli, ["apps", "domains", "app-1"])
    assert "No custom domains" in res.output


def test_find_domain_reports_owner_and_remedy(monkeypatch):
    _patch(monkeypatch, FakeClient())
    res = CliRunner().invoke(cli, ["apps", "find-domain", "old.example"])
    assert "app-1" in res.output
    assert "operationsdo do apps release-domain app-1 --domain old.example" in res.output


def test_find_domain_unclaimed(monkeypatch):
    _patch(monkeypatch, FakeClient())
    res = CliRunner().invoke(cli, ["apps", "find-domain", "nobody.example"])
    assert "No app claims nobody.example" in res.output


# ── operationsdo do apps release-domain ─────────────────────────────────────────────────────
def test_release_domain_removes_only_the_named_one(monkeypatch):
    client = FakeClient()
    _patch(monkeypatch, client)
    res = CliRunner().invoke(cli, ["apps", "release-domain", "app-1",
                                   "--domain", "old.example", "--yes"])
    assert res.exit_code == 0, res.output
    _, body = client.puts[0]
    assert [d["domain"] for d in body["spec"]["domains"]] == ["demo.co"]


def test_release_domain_noop_when_absent(monkeypatch):
    client = FakeClient()
    _patch(monkeypatch, client)
    res = CliRunner().invoke(cli, ["apps", "release-domain", "app-1",
                                   "--domain", "absent.example", "--yes"])
    assert "Nothing to do" in res.output
    assert client.puts == []


def test_release_domain_dry_run_writes_nothing(monkeypatch):
    client = FakeClient()
    _patch(monkeypatch, client)
    res = CliRunner().invoke(cli, ["--dry-run", "apps", "release-domain", "app-1",
                                   "--domain", "old.example"])
    assert "[dry-run]" in res.output
    assert client.puts == []


def test_release_domain_writes_backup(monkeypatch, tmp_path):
    client = FakeClient()
    _patch(monkeypatch, client)
    backup = tmp_path / "spec.json"
    CliRunner().invoke(cli, ["apps", "release-domain", "app-1", "--domain", "old.example",
                             "--backup", str(backup), "--yes"])
    saved = json.loads(backup.read_text())
    assert [d["domain"] for d in saved["domains"]] == ["demo.co", "old.example"]


def test_release_domain_aborts_without_confirmation(monkeypatch):
    client = FakeClient()
    _patch(monkeypatch, client)
    res = CliRunner().invoke(cli, ["apps", "release-domain", "app-1",
                                   "--domain", "old.example"], input="n\n")
    assert res.exit_code != 0
    assert client.puts == []


# ── operationsdo do apps spec ───────────────────────────────────────────────────────────────
def test_spec_writes_file(monkeypatch, tmp_path):
    _patch(monkeypatch, FakeClient())
    out = tmp_path / "spec.json"
    res = CliRunner().invoke(cli, ["apps", "spec", "app-1", "-o", str(out)])
    assert res.exit_code == 0
    assert json.loads(out.read_text())["name"] == "demo-prod"


# ── delete ──────────────────────────────────────────────────────────────────────
NO_DOMAIN_SPEC = {"name": "demo-prod", "domains": [], "services": [{"name": "web"}]}


def test_delete_refuses_while_a_custom_domain_is_attached(monkeypatch):
    """Deleting an app that still owns a domain strands DNS records DO thinks it manages."""
    client = FakeClient()  # SPEC has two domains
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, ["apps", "delete", "app-1", "--yes"])
    assert result.exit_code != 0
    assert "release-domain" in result.output
    assert client.deletes == []


def test_delete_refuses_on_name_mismatch(monkeypatch):
    """--expect-name turns a mistyped app id into a loud failure, not a wrong deletion."""
    client = FakeClient(NO_DOMAIN_SPEC)
    _patch(monkeypatch, client)
    result = CliRunner().invoke(
        cli, ["apps", "delete", "app-1", "--expect-name", "something-else", "--yes"]
    )
    assert result.exit_code != 0
    assert "refusing to delete" in result.output
    assert client.deletes == []


def test_delete_removes_app_when_clean(monkeypatch):
    client = FakeClient(NO_DOMAIN_SPEC)
    _patch(monkeypatch, client)
    result = CliRunner().invoke(
        cli, ["apps", "delete", "app-1", "--expect-name", "demo-prod", "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert client.deletes == ["/apps/app-1"]


def test_delete_writes_backup_before_deleting(monkeypatch, tmp_path):
    client = FakeClient(NO_DOMAIN_SPEC)
    _patch(monkeypatch, client)
    backup = tmp_path / "spec.json"
    result = CliRunner().invoke(
        cli, ["apps", "delete", "app-1", "--backup", str(backup), "--yes"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(backup.read_text())["name"] == "demo-prod"


def test_delete_dry_run_does_not_call_the_api(monkeypatch):
    client = FakeClient(NO_DOMAIN_SPEC)
    _patch(monkeypatch, client)
    result = CliRunner().invoke(cli, ["--dry-run", "apps", "delete", "app-1", "--yes"])
    assert result.exit_code == 0, result.output
    assert client.deletes == []
