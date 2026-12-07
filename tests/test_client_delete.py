"""`client delete`: asks for the slug, deletes by id, shows why operations.do refused."""

import click
import pytest
from click.testing import CliRunner

from operations.commands import client_sync


@pytest.fixture
def calls(monkeypatch):
    seen = []

    def request(method, url, headers, payload=None):
        seen.append((method, url.split("/api/v1")[-1]))
        if method == "GET":
            return [{"id": "id-1", "slug": "oldshop", "name": "Old shop"}]
        if seen[0] == "refuse":
            raise click.ClickException("operations.do: oldshop is not empty: it still has machines.")

    monkeypatch.setattr(client_sync, "_request", request)
    return seen


def run(*args, **kw):
    return CliRunner().invoke(client_sync.client_group, ["delete", *args, "--token", "t", "--api-url", "https://x.example.com"],
                              obj={"config": {}}, **kw)


def deleted(calls):
    return [c for c in calls if c[0] == "DELETE"]


def test_deletes_after_the_slug_is_typed(calls):
    result = run("oldshop", input="oldshop\n")
    assert result.exit_code == 0, result.output
    assert len(deleted(calls)) == 1 and deleted(calls)[0][1].endswith("/user/clients/id-1")


@pytest.mark.parametrize("args,typed", [(("oldshop",), "yes\n"), (("oldshop", "--confirm", "other"), None), (("nosuch", "--confirm", "nosuch"), None)])
def test_a_wrong_name_deletes_nothing(calls, args, typed):
    assert run(*args, input=typed).exit_code == 1
    assert not deleted(calls)


def test_a_refusal_is_shown(calls):
    calls.append("refuse")
    result = run("oldshop", "--confirm", "oldshop")
    assert result.exit_code == 1 and "still has machines" in result.output
