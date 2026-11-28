"""Which credential the fleet-wide crypto census uses.

An rc's ``OPERATIONS_API_KEY`` is scoped to ONE client — that is the point of it.
The census is fleet-wide by nature: it counts key versions across every client's
encrypted columns, so it needs ``clients:read`` and came back **403** on every
project rc, including operations.do's own. The fix is a second, clearly-named rc
key rather than widening the per-client one, which would hand each project's CI
the whole fleet.
"""

from operations.commands.crypto_keys import FLEET_KEY, _fleet_token

CLIENT_KEY = "ops_client_scoped_key"
FLEET_VALUE = "ops_fleet_scoped_key"


def test_an_explicit_token_wins():
    config = {"OPERATIONS_API_KEY": CLIENT_KEY, FLEET_KEY: FLEET_VALUE}
    assert _fleet_token(config, "ops_explicit") == "ops_explicit"


def test_the_rc_fleet_key_is_preferred_over_the_client_key():
    config = {"OPERATIONS_API_KEY": CLIENT_KEY, FLEET_KEY: FLEET_VALUE}
    assert _fleet_token(config, None) == FLEET_VALUE


def test_without_a_fleet_key_it_defers_to_the_usual_credential():
    # Returning None lets _headers fall back to OPERATIONS_API_KEY / SAAS_TOKEN,
    # which is right for an install that has only ever had one key.
    assert _fleet_token({"OPERATIONS_API_KEY": CLIENT_KEY}, None) is None


def test_an_empty_fleet_key_is_not_a_credential():
    config = {"OPERATIONS_API_KEY": CLIENT_KEY, FLEET_KEY: ""}
    assert _fleet_token(config, None) is None


def test_audit_accepts_token():
    """The option has to exist, or the documented escape hatch is a lie."""
    from operations.commands.crypto_keys import audit

    assert "--token" in {
        option for param in audit.params for option in getattr(param, "opts", [])
    }


# ── retire-key on an install with no CRYPTO_TARGETS ──────────────────────────
#
# operations.do declares none — it has an endpoint instead — and `retire-key`
# used to abort with "this rc declares no CRYPTO_TARGETS" on the one install the
# command was written for.

import pytest

from operations.commands import crypto_app

OPS_API_PAYLOAD = {
    "primary_master_version": "v3",
    "master_versions_available": ["v3", "legacy"],
    "columns": [
        {"column": "cloud_api_token.token", "versions": {"v3": 2}},
        {"column": "client.dek_wrapped", "versions": {"v2": 1, "v3": 21}},
    ],
    "keyring_error": None,
}


def test_the_api_census_is_normalised_into_this_modules_shape(monkeypatch):
    # The two paths must agree on what "in use" means; they name it differently.
    class Response:
        @staticmethod
        def json():
            return {"data": OPS_API_PAYLOAD}

    monkeypatch.setattr("operations.commands.client_sync._api_base",
                        lambda config, url: "https://api.example")
    monkeypatch.setattr("operations.commands.client_sync._headers",
                        lambda config, token: {})
    monkeypatch.setattr("operations.commands.crypto_keys._get_domain_first",
                        lambda *a, **k: Response())

    report = crypto_app.api_report(None, {})

    assert report["primary_version"] == "v3"
    assert report["versions_available"] == ["v3", "legacy"]
    assert report["columns"] == OPS_API_PAYLOAD["columns"]


def test_the_primary_key_can_never_be_retired():
    blockers = crypto_app.blockers_for("operations.do", {
        "primary_version": "v3", "versions_available": ["v3"],
        "columns": [{"column": "t.c", "versions": {"v3": 2}}]}, "v3")
    assert any("PRIMARY key" in b for b in blockers)


def test_a_key_with_live_values_is_blocked_and_the_counts_are_named():
    blockers = crypto_app.blockers_for("operations.do", {
        "primary_version": "v3", "versions_available": ["v3", "v2"],
        "columns": [{"column": "client.dek_wrapped", "versions": {"v2": 1, "v3": 21}}]}, "v2")
    assert len(blockers) == 1
    assert "client.dek_wrapped=1" in blockers[0]


def test_a_key_with_nothing_behind_it_is_not_blocked():
    assert crypto_app.blockers_for("operations.do", {
        "primary_version": "v3", "versions_available": ["v3", "v2"],
        "columns": [{"column": "t.c", "versions": {"v3": 2}}]}, "v2") == []
