"""`secrets rotate` of an SMTP password: only the account-wide SMTP2GO calls use the wider key."""

import pytest

from operations.commands import secrets_cmd
from operations.secrets import engine

RC = {"OPERATIONS_API_KEY": "client-key", "OPERATIONS_CLIENT_ID": "myapp"}


@pytest.fixture(autouse=True)
def _keys(monkeypatch):
    for name in ("OPERATIONS_SMTP2GO_API_KEY", "OPERATIONS_ADMIN_TOKEN"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(secrets_cmd, "api_for", lambda config, token=None: token)


def test_without_a_wider_key_everything_uses_the_clients_own():
    deps = secrets_cmd._deps(RC)
    assert (deps.api, deps.smtp2go_api) == ("client-key", "client-key")


@pytest.mark.parametrize("name", ["OPERATIONS_SMTP2GO_API_KEY", "OPERATIONS_ADMIN_TOKEN"])
def test_a_wider_key_is_used_for_smtp2go_only(monkeypatch, name):
    monkeypatch.setenv(name, "wide-key")
    deps = secrets_cmd._deps(RC)
    assert (deps.api, deps.smtp2go_api) == ("client-key", "wide-key")


def test_the_user_is_looked_up_with_the_smtp2go_key():
    class Wide:
        def get(self, path):
            if path == "/smtp2go/keys":
                return [{"id": "k1"}]
            return {"accounts": [{"kind": "account", "smtp_users": [{"username": "myapp-prod"}]}]}

    deps = engine.Deps(RC, None, None, None, None, smtp2go_api=Wide())     # api=None: using it would crash
    assert engine._smtp2go_target(deps, "myapp-prod") == ("k1", None)


def test_a_client_named_by_slug_is_resolved_to_its_id_once():
    class Api:
        calls = 0

        def get(self, path):
            assert path == "/user/clients"
            self.calls += 1
            return [{"slug": "other", "id": "id-1"}, {"slug": "myapp", "id": "id-2"}]

    api = Api()
    deps = engine.Deps(RC, api, None, None, None)
    assert (deps.client_id, deps.client_id, api.calls) == ("id-2", "id-2", 1)
    with pytest.raises(engine.RotationError, match="No client 'gone'"):
        engine.Deps({"OPERATIONS_CLIENT_ID": "gone"}, api, None, None, None).client_id
