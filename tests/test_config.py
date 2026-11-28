

# ── a key-only droplet is a valid droplet ───────────────────────────────────


def test_a_key_only_droplet_validates_without_a_password():
    """Password and key are alternatives, not both required.

    `operationsdo droplet harden` applies [[ssh]] disable_password = true, so a properly
    hardened droplet CANNOT have a password. Requiring DROPLET_PASSWORD made
    every SSH command reject that box with "Missing required config keys"
    while nothing was actually missing.
    """
    from operations.config import validate

    validate(
        {"DROPLET_IP": "1.2.3.4", "DROPLET_USER": "root",
         "DROPLET_PASSWORD": "", "DROPLET_SSH_KEY_B64": "BASE64KEY"},
        ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD"],
    )


def test_a_key_path_also_satisfies_it():
    from operations.config import validate

    validate(
        {"DROPLET_IP": "1.2.3.4", "DROPLET_USER": "root",
         "DROPLET_SSH_KEY_PATH": "keys/x.pem"},
        ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD"],
    )


def test_no_credential_at_all_is_still_refused():
    """The check must still bite — a droplet with neither is unreachable."""
    import click
    import pytest

    from operations.config import validate

    with pytest.raises(click.UsageError) as exc:
        validate({"DROPLET_IP": "1.2.3.4", "DROPLET_USER": "root"},
                 ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD"])
    assert "DROPLET_PASSWORD" in str(exc.value)


def test_other_missing_keys_are_unaffected():
    import click
    import pytest

    from operations.config import validate

    with pytest.raises(click.UsageError) as exc:
        validate({"DROPLET_SSH_KEY_B64": "K"}, ["DROPLET_IP", "DROPLET_PASSWORD"])
    assert "DROPLET_IP" in str(exc.value)
