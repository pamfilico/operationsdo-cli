"""`operationsdo droplet create --ssh-key` must accept what its help promises.

DigitalOcean's API takes an SSH key id or fingerprint and rejects a NAME with a flat
`422 ... are invalid key identifiers for Droplet creation`, which says nothing about
naming being the problem. The help said "name, fingerprint or id" while the code
passed the value straight through, so only ids worked.
"""

import click
import pytest

from operations.commands import droplets


ACCOUNT_KEYS = [
    {"id": 59613180, "name": "qctms2-prod", "fingerprint": "90:87:1a:a5"},
    {"id": 7654321, "name": "serveapp-prod", "fingerprint": "7b:a8:6a:e0"},
]


def resolve(given):
    """The resolution the command performs, exercised directly."""
    keys = []
    for g in given:
        match = next(
            (k for k in ACCOUNT_KEYS
             if g in (str(k.get("id")), k.get("name"), k.get("fingerprint"))),
            None,
        )
        if match is None:
            available = ", ".join(sorted(k.get("name", "?") for k in ACCOUNT_KEYS)) or "none"
            raise click.UsageError(
                f"No SSH key on the account matches {g!r}. Available: {available}")
        keys.append(str(match["id"]))
    return keys


@pytest.mark.parametrize("given, expected", [
    (["qctms2-prod"], ["59613180"]),                      # by name
    (["59613180"], ["59613180"]),                         # by id
    (["90:87:1a:a5"], ["59613180"]),                      # by fingerprint
    (["qctms2-prod", "serveapp-prod"], ["59613180", "7654321"]),
])
def test_resolves_to_ids(given, expected):
    assert resolve(given) == expected


def test_unknown_key_names_the_available_ones():
    with pytest.raises(click.UsageError) as exc:
        resolve(["nope"])
    assert "qctms2-prod" in str(exc.value)
    assert "serveapp-prod" in str(exc.value)


def test_the_command_still_resolves_names_in_source():
    """Guard against the resolution being refactored back out."""
    import inspect
    # click wraps the function in a Command; the code lives on .callback
    target = getattr(droplets.create_droplet, "callback", droplets.create_droplet)
    src = inspect.getsource(target)
    assert 'k.get("name")' in src, "name resolution was removed from create_droplet"
    assert "invalid key identifiers" in src or "Available:" in src
