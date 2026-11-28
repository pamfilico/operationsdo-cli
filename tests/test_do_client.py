"""Tests for the DigitalOcean API client — token resolution and pagination."""

import click
import pytest

from operations import do_client
from operations.do_client import DigitalOceanClient, resolve_token


# ── token resolution ────────────────────────────────────────────────────────────
def test_token_is_never_read_from_the_rc(monkeypatch):
    # The fleet's rcs no longer carry a DigitalOcean token; one left in an rc must not be used.
    monkeypatch.delenv("DIGITALOCEAN_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(do_client, "_token_from_doctl", lambda: "from-doctl")
    assert resolve_token({"DO_API_TOKEN": "from-rc"}) == "from-doctl"


def test_token_falls_back_to_env(monkeypatch):
    monkeypatch.setenv("DIGITALOCEAN_ACCESS_TOKEN", "from-env")
    monkeypatch.setattr(do_client, "_token_from_doctl", lambda: None)
    assert resolve_token({}) == "from-env"


def test_do_api_token_in_the_environment_is_not_read(monkeypatch):
    monkeypatch.setenv("DO_API_TOKEN", "old-name")
    monkeypatch.delenv("DIGITALOCEAN_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(do_client, "_token_from_doctl", lambda: "from-doctl")
    assert resolve_token({}) == "from-doctl"


def test_token_falls_back_to_doctl(monkeypatch):
    monkeypatch.delenv("DIGITALOCEAN_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(do_client, "_token_from_doctl", lambda: "from-doctl")
    assert resolve_token({}) == "from-doctl"


def test_missing_token_raises_with_guidance(monkeypatch):
    monkeypatch.delenv("DIGITALOCEAN_ACCESS_TOKEN", raising=False)
    monkeypatch.setattr(do_client, "_token_from_doctl", lambda: None)
    with pytest.raises(click.ClickException) as exc:
        resolve_token({})
    assert "doctl auth init" in str(exc.value) and "does not carry" in str(exc.value)


def test_doctl_token_parsed_from_config(tmp_path, monkeypatch):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("access-token: dop_v1_abc123\ncontext: default\n")
    monkeypatch.setattr(do_client, "_doctl_config_path", lambda: cfg)
    assert do_client._token_from_doctl() == "dop_v1_abc123"


def test_doctl_token_missing_file_is_none(tmp_path, monkeypatch):
    monkeypatch.setattr(do_client, "_doctl_config_path", lambda: tmp_path / "nope.yaml")
    assert do_client._token_from_doctl() is None


# ── pagination ──────────────────────────────────────────────────────────────────
class FakeResponse:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.content = b"x"

    def json(self):
        return self._payload


def test_paginate_follows_next_link(monkeypatch):
    client = DigitalOceanClient("tok")
    pages = [
        {"apps": [{"id": 1}], "links": {"pages": {"next": "https://.../apps?page=2"}}},
        {"apps": [{"id": 2}], "links": {"pages": {}}},
    ]
    calls = []

    def fake_get(url, params=None, timeout=None):
        calls.append(params["page"])
        return FakeResponse(pages[params["page"] - 1])

    monkeypatch.setattr(client._session, "get", fake_get)
    assert [a["id"] for a in client.paginate("/apps", "apps")] == [1, 2]
    assert calls == [1, 2]


def test_paginate_stops_without_links(monkeypatch):
    client = DigitalOceanClient("tok")
    monkeypatch.setattr(
        client._session, "get",
        lambda url, params=None, timeout=None: FakeResponse({"apps": [{"id": 1}]}),
    )
    assert len(client.paginate("/apps", "apps")) == 1


def test_api_error_surfaces_digitalocean_message(monkeypatch):
    client = DigitalOceanClient("tok")
    monkeypatch.setattr(
        client._session, "get",
        lambda url, params=None, timeout=None: FakeResponse(
            {"id": "unprocessable_entity",
             "message": "Record is managed by an App on this account, and cannot be deleted"},
            status=422,
        ),
    )
    with pytest.raises(click.ClickException) as exc:
        client.get("/whatever")
    assert "managed by an App" in str(exc.value)


def test_empty_body_returns_empty_dict(monkeypatch):
    client = DigitalOceanClient("tok")

    class Empty:
        status_code = 204
        content = b""

    monkeypatch.setattr(client._session, "delete", lambda url, timeout=None: Empty())
    assert client.delete("/x") == {}
