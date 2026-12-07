"""Tests for `operationsdo do snapshots` / `operationsdo do machines` — the lost-key recovery surface.

These are not about HTTP. They are about the two mistakes that make a recovery fail expensively:

  1. reading a snapshot id off the snapshot ACTION, which never carries one (`create` must say so
     out loud rather than printing a response that looks complete);
  2. booting a clone with NO key you hold, which repeats the original lockout at full price
     (`restore` must refuse to do it silently).

Plus the one that costs money quietly: a destroy that reports success and leaves the machine
running, which `machines destroy` must turn into a non-zero exit rather than a cheerful dump.
"""

import json

from click.testing import CliRunner

from operations.cli import cli
from operations.commands import do_snapshots as cmd
from sdk_http import FakeApiSdk

#: The shape operations.do actually returns — note `size_gb`, not the provider's `size_gigabytes`.
SNAPSHOTS = [
    {"id": 248310547, "name": "rescue-mechanics", "size_gb": 7.3,
     "resource_id": 604093442, "created_at": "2026-10-01T09:00:00Z"},
    {"id": 248310546, "name": "rescue-accounting", "size_gb": 6.1,
     "resource_id": 604413159, "created_at": "2026-10-01T09:05:00Z"},
    {"id": 999, "name": "unrelated-box-backup", "size_gb": 2.0,
     "resource_id": 123, "created_at": "2026-09-01T00:00:00Z"},
]


class FakeApi(FakeApiSdk):
    """Records what the CLI asked for, replays canned answers."""

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def get(self, path, params=None):
        self.calls.append(("GET", path, None))
        return self.responses.get(path, self.responses.get("*"))

    def post(self, path, body=None):
        self.calls.append(("POST", path, body))
        return self.responses.get(path, self.responses.get("*", {}))

    def delete(self, path, json_body=None):
        self.calls.append(("DELETE", path, json_body))
        return self.responses.get(path, self.responses.get("*", {}))


def _patch(monkeypatch, api):
    monkeypatch.setattr(cmd, "_client", lambda ctx: api)
    return api


def _run(args, input=None):
    return CliRunner().invoke(cli, args, input=input, obj={"config": {}})


# ---- the group is actually reachable as `ops do ...` -------------------------------------

def test_do_group_is_registered_on_the_cli():
    res = _run(["do", "--help"])
    assert res.exit_code == 0
    assert "snapshots" in res.output and "machines" in res.output


# ---- list --------------------------------------------------------------------------------

def test_snapshots_list_shows_size_because_size_is_what_bills(monkeypatch):
    _patch(monkeypatch, FakeApi({"/sdk/machine-snapshots": SNAPSHOTS}))
    res = _run(["do", "snapshots", "list"])
    assert res.exit_code == 0
    assert "248310547" in res.output and "7.3G" in res.output
    assert "15.4G" in res.output                      # 7.3 + 6.1 + 2.0
    assert "billed until deleted" in res.output


def test_snapshots_list_filters_by_machine(monkeypatch):
    _patch(monkeypatch, FakeApi({"/sdk/machine-snapshots": SNAPSHOTS}))
    res = _run(["do", "snapshots", "list", "--machine", "604093442"])
    assert "248310547" in res.output
    assert "248310546" not in res.output              # a different machine's disk
    assert "1 snapshot(s)" in res.output


def test_snapshots_list_asks_the_server_to_filter_by_name(monkeypatch):
    api = _patch(monkeypatch, FakeApi({"*": SNAPSHOTS}))
    res = _run(["do", "snapshots", "list", "--contains", "rescue"])
    assert api.calls[0][1] == "/sdk/machine-snapshots?name_contains=rescue"
    # and it still filters locally, so an older backend that ignores the query is not trusted blind
    assert "2 snapshot(s)" in res.output
    assert "unrelated-box-backup" not in res.output


def test_size_is_read_under_either_name(monkeypatch):
    """operations.do says `size_gb`, the provider says `size_gigabytes`. Printing `?` for a real
    charge is how a forgotten 22G snapshot bills forever with nothing on screen."""
    _patch(monkeypatch, FakeApi({"/sdk/machine-snapshots": [
        {"id": 1, "name": "ops-shape", "size_gb": 7.3},
        {"id": 2, "name": "provider-shape", "size_gigabytes": 6.1},
    ]}))
    out = _run(["do", "snapshots", "list"]).output
    assert "7.3G" in out and "6.1G" in out and "13.4G" in out
    assert "?" not in out


def test_snapshots_list_says_nothing_rather_than_printing_an_empty_table(monkeypatch):
    _patch(monkeypatch, FakeApi({"/sdk/machine-snapshots": []}))
    assert "no snapshots" in _run(["do", "snapshots", "list"]).output


# ---- create: the id is NOT in the response ----------------------------------------------

def test_create_tells_you_the_id_is_missing_and_how_to_find_it(monkeypatch):
    """The provider's snapshot action returns an action id only. Printing it without comment is how
    a caller records None and loses the handle on a disk it just paid to copy."""
    api = _patch(monkeypatch, FakeApi({"*": {"action_id": 1234, "status": "in-progress"}}))
    res = _run(["do", "snapshots", "create", "--machine", "604093442", "--name", "rescue-x"])
    assert res.exit_code == 0
    assert api.calls[0] == ("POST", "/sdk/machines/604093442/action",
                            {"type": "snapshot", "name": "rescue-x"})
    assert "is NOT in that response" in res.output
    assert "operationsdo do snapshots list --contains rescue-x" in res.output


# ---- restore: a clone with no key you hold is the original mistake, repeated -------------

def test_restore_passes_the_snapshot_id_as_the_image(monkeypatch):
    """There is no restore endpoint — a snapshot id IS a bootable image."""
    api = _patch(monkeypatch, FakeApi({"*": {"id": 606034984, "status": "new"}}))
    res = _run(["do", "snapshots", "restore", "248310547",
                "--name", "rescue-clone", "--key-id", "59825100"])
    assert res.exit_code == 0
    method, path, body = api.calls[0]
    assert (method, path) == ("POST", "/sdk/machines")
    assert body["image"] == "248310547"
    assert body["ssh_keys"] == [59825100]
    assert "operationsdo do machines get 606034984" in res.output   # not reachable yet, and it says so


def test_restore_without_a_key_must_be_confirmed(monkeypatch):
    api = _patch(monkeypatch, FakeApi({"*": {"id": 1}}))
    res = _run(["do", "snapshots", "restore", "248310547", "--name", "c"], input="n\n")
    assert res.exit_code != 0
    assert api.calls == []                            # nothing was provisioned
    assert "NO key you hold" in res.output


def test_restore_without_a_key_proceeds_if_confirmed(monkeypatch):
    api = _patch(monkeypatch, FakeApi({"*": {"id": 1}}))
    res = _run(["do", "snapshots", "restore", "248310547", "--name", "c"], input="y\n")
    assert res.exit_code == 0
    assert api.calls[0][2]["ssh_keys"] is None


def test_restore_takes_multiple_keys(monkeypatch):
    api = _patch(monkeypatch, FakeApi({"*": {"id": 1}}))
    _run(["do", "snapshots", "restore", "s", "--name", "c",
          "--key-id", "1", "--key-id", "2"])
    assert api.calls[0][2]["ssh_keys"] == [1, 2]


# ---- delete: irreversible, and usually the last copy ------------------------------------

def test_delete_requires_confirmation(monkeypatch):
    api = _patch(monkeypatch, FakeApi({"*": {"deleted": True}}))
    res = _run(["do", "snapshots", "delete", "248310547"], input="n\n")
    assert res.exit_code != 0
    assert api.calls == []
    assert "only copy" in res.output


def test_delete_with_yes_targets_that_snapshot(monkeypatch):
    api = _patch(monkeypatch, FakeApi({"*": {"id": "248310547", "deleted": True}}))
    res = _run(["do", "snapshots", "delete", "248310547", "--yes"])
    assert res.exit_code == 0
    assert api.calls[0] == ("DELETE", "/sdk/machine-snapshots/248310547", None)


# ---- machines ----------------------------------------------------------------------------

def test_machines_list_tabulates(monkeypatch):
    _patch(monkeypatch, FakeApi({"/sdk/machines": [
        {"id": 1, "name": "harvest-food", "status": "active", "ip": "1.2.3.4"}]}))
    res = _run(["do", "machines", "list"])
    assert "harvest-food" in res.output and "1.2.3.4" in res.output
    assert "1 machine(s)" in res.output


def test_machines_list_passes_the_tag_filter_to_the_api(monkeypatch):
    api = _patch(monkeypatch, FakeApi({"*": []}))
    _run(["do", "machines", "list", "--tag", "harvest"])
    assert api.calls[0][1] == "/sdk/machines?tag=harvest"


def test_destroy_that_is_not_verified_gone_fails_loudly(monkeypatch):
    """A destroy reporting success over a machine that is still running bills by the hour,
    invisibly. Exit non-zero so a script cannot walk past it."""
    _patch(monkeypatch, FakeApi({"*": {"id": 1, "destroyed": True, "verified_gone": False}}))
    res = _run(["do", "machines", "destroy", "1", "--yes"])
    assert res.exit_code != 0
    assert "NOT verified gone" in res.output


def test_destroy_verified_gone_succeeds(monkeypatch):
    _patch(monkeypatch, FakeApi({"*": {"id": 1, "destroyed": True, "verified_gone": True}}))
    assert _run(["do", "machines", "destroy", "1", "--yes"]).exit_code == 0


def test_destroy_requires_confirmation(monkeypatch):
    api = _patch(monkeypatch, FakeApi({"*": {}}))
    res = _run(["do", "machines", "destroy", "1"], input="n\n")
    assert res.exit_code != 0 and api.calls == []


# ---- the key: environment first (admin token), then the rc; no rc at all must not crash -----

class _Ctx:
    def __init__(self, obj):
        self.obj = obj


def test_client_takes_the_environment_key_when_there_is_no_rc(monkeypatch):
    monkeypatch.setenv("OPERATIONS_API_KEY", "ops_envkey")
    monkeypatch.setenv("OPERATIONS_API_URL", "https://ops.example")
    seen = {}
    monkeypatch.setattr(cmd, "OpsApiClient", lambda url, key: seen.update(url=url, key=key) or object())
    cmd._client(_Ctx({"config": None}))
    assert seen == {"url": "https://ops.example", "key": "ops_envkey"}


def test_client_environment_key_wins_over_the_rc(monkeypatch):
    monkeypatch.setenv("OPERATIONS_API_KEY", "ops_envkey")
    monkeypatch.delenv("OPERATIONS_API_URL", raising=False)
    seen = {}
    monkeypatch.setattr(cmd, "OpsApiClient", lambda url, key: seen.update(url=url, key=key) or object())
    cmd._client(_Ctx({"config": {"OPERATIONS_API_KEY": "ops_rckey", "OPERATIONS_API_URL": "https://rc.example"}}))
    assert seen == {"url": "https://rc.example", "key": "ops_envkey"}


def test_client_without_any_key_is_a_usage_error(monkeypatch):
    import click
    import pytest
    monkeypatch.delenv("OPERATIONS_API_KEY", raising=False)
    monkeypatch.delenv("OPERATIONS_API_URL", raising=False)
    with pytest.raises(click.UsageError):
        cmd._client(_Ctx({"config": None}))
