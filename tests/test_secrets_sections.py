"""[rotation:…] sections: parsing, refusals, and writing values only inside the target section."""

from pathlib import Path

import pytest

from operations.commands.upsert_var import _var_name
from operations.secrets.sections import RotationError, load_sections, section_for, set_in_section

RC = """[DEFAULT]
OPERATIONS_API_URL=https://ops.example.com
keys = NOT_A_FIELD_OF_ANY_ROTATION

[production]
NEXTAUTH_SECRET=old-secret
SMTP_USER=myapp-prod
SMTP_PASSWORD=old-pass
EMAIL_SERVER_USER=myapp-prod
EMAIL_SERVER_PASSWORD=old-pass

[staging-local]
NEXTAUTH_SECRET=local
SMTP_PASSWORD=

[rotation:base64url32]
keys  = NEXTAUTH_SECRET
check = http:/api/auth/session=200, nolog:JWEDecryptionFailed

[rotation:smtp2go]
keys = SMTP_PASSWORD, EMAIL_SERVER_PASSWORD
"""


def _rc(tmp_path, text=RC) -> Path:
    p = tmp_path / ".operationsdorc"
    p.write_text(text)
    return p


def test_both_sections_parse_with_their_method(tmp_path):
    std, smtp = load_sections(_rc(tmp_path), "production")
    assert (std.name, std.method, std.generator, std.keys) == ("rotation:base64url32", "standard", "base64url32",
                                                              ["NEXTAUTH_SECRET"])
    assert std.checks == ["http:/api/auth/session=200", "nolog:JWEDecryptionFailed"]
    assert (smtp.method, smtp.generator, smtp.keys) == ("smtp2go", None, ["SMTP_PASSWORD", "EMAIL_SERVER_PASSWORD"])
    assert section_for([std, smtp], "EMAIL_SERVER_PASSWORD") is smtp


@pytest.mark.parametrize("extra, message", [
    ("[rotation:rot13]\nkeys = NEXTAUTH_SECRET\n", "unknown rotation"),
    ("[rotation:base64url32]\nkeys = NEXTAUTH_SECRET\nvalue = x\n", "unknown field"),
    ("[rotation:base64url32]\nkeys = NOT_IN_PRODUCTION\n", "not in [production]"),
])
def test_refusals(tmp_path, extra, message):
    text = RC.split("[rotation:base64url32]")[0] + extra
    with pytest.raises(RotationError, match=message.replace("[", r"\[").replace("]", r"\]")):
        load_sections(_rc(tmp_path, text), "production")


def test_a_key_in_two_sections_is_refused(tmp_path):
    text = RC.replace("keys = SMTP_PASSWORD, EMAIL_SERVER_PASSWORD", "keys = SMTP_PASSWORD, NEXTAUTH_SECRET")
    with pytest.raises(RotationError, match="both"):
        load_sections(_rc(tmp_path, text), "production")


def test_an_undeclared_key_names_the_section_to_add(tmp_path):
    with pytest.raises(RotationError, match=r"\[rotation:base64url32\]"):
        section_for(load_sections(_rc(tmp_path), "production"), "REDIS_URL")


def test_values_are_written_only_inside_the_target_section():
    out = set_in_section(RC, "production", {"NEXTAUTH_SECRET": "N" * 43})
    assert "[production]\nNEXTAUTH_SECRET=" + "N" * 43 in out
    assert "[staging-local]\nNEXTAUTH_SECRET=local" in out
    assert out.count("N" * 43) == 1


def test_a_value_that_would_not_survive_the_env_chain_is_refused():
    with pytest.raises(RotationError, match="refusing"):
        set_in_section(RC, "production", {"NEXTAUTH_SECRET": "a$b c"})


def test_a_bare_rc_maps_to_the_variable_ci_reads():
    assert _var_name(Path(".operationsdorc")) == "OPERATIONSDORC"
    assert _var_name(Path("suite.operationsdorc")) == "SUITE_OPERATIONSDORC"


# ── named instances: one section per secret (docs/specs/suite-subapp-rcs.md) ─────────────────────────────────

SUITE = """[production]
NEXTAUTH_SECRET_WEB=a
NEXTAUTH_SECRET_API=b
MAGIC_LINK_SECRET_WEB=c
EMAIL_SERVER_PASSWORD_WEB=p1
EMAIL_SERVER_PASSWORD_API=p2

[rotation:base64url32:web-nextauth]
keys = NEXTAUTH_SECRET_WEB

[rotation:base64url32:api-nextauth]
keys = NEXTAUTH_SECRET_API
check = nolog:JWEDecryptionFailed

[rotation:base64url32:MAGIC_LINK_SECRET_WEB]
keys = MAGIC_LINK_SECRET_WEB

[rotation:smtp2go:web]
keys = EMAIL_SERVER_PASSWORD_WEB

[rotation:smtp2go:api]
keys = EMAIL_SERVER_PASSWORD_API
"""


def test_named_instances_of_one_method_each_rotate_their_own_key(tmp_path):
    sections = load_sections(_rc(tmp_path, SUITE), "production")
    assert [(s.name, s.method, s.generator, s.keys) for s in sections] == [
        ("rotation:base64url32:web-nextauth", "standard", "base64url32", ["NEXTAUTH_SECRET_WEB"]),
        ("rotation:base64url32:api-nextauth", "standard", "base64url32", ["NEXTAUTH_SECRET_API"]),
        ("rotation:base64url32:MAGIC_LINK_SECRET_WEB", "standard", "base64url32", ["MAGIC_LINK_SECRET_WEB"]),
        ("rotation:smtp2go:web", "smtp2go", None, ["EMAIL_SERVER_PASSWORD_WEB"]),
        ("rotation:smtp2go:api", "smtp2go", None, ["EMAIL_SERVER_PASSWORD_API"]),
    ]
    assert sections[1].checks == ["nolog:JWEDecryptionFailed"]
    # matched by KEY as before; the label is only a name
    assert section_for(sections, "NEXTAUTH_SECRET_API").name == "rotation:base64url32:api-nextauth"
    assert section_for(sections, "EMAIL_SERVER_PASSWORD_WEB").name == "rotation:smtp2go:web"
    assert section_for(sections, "rotation:smtp2go:api").keys == ["EMAIL_SERVER_PASSWORD_API"]


@pytest.mark.parametrize("header, message", [
    ("[rotation:base64url32:]", "empty label"),
    ("[rotation:rot13:web]", "unknown rotation 'rot13'"),
])
def test_a_named_instance_still_needs_a_known_method_and_a_label(tmp_path, header, message):
    text = "[production]\nX=1\n\n" + header + "\nkeys = X\n"
    with pytest.raises(RotationError, match=message):
        load_sections(_rc(tmp_path, text), "production")


def test_one_key_in_two_named_instances_is_refused(tmp_path):
    text = SUITE.replace("keys = NEXTAUTH_SECRET_API", "keys = NEXTAUTH_SECRET_WEB")
    with pytest.raises(RotationError, match="both"):
        load_sections(_rc(tmp_path, text), "production")


def test_secrets_list_shows_every_named_instance(tmp_path, monkeypatch):
    from click.testing import CliRunner

    from operations.cli import cli
    from operations.commands import secrets_cmd

    rc = _rc(tmp_path, "[DEFAULT]\nOPERATIONS_API_URL=https://ops.example.com\n\n" + SUITE)

    class FakeApi:
        def get(self, path, params=None):
            return [{"status": "done", "created_at": "2026-12-01T10:00:00"}] if params["key"].endswith("_API") else []

    class FakeDeps:
        api = FakeApi()
        client_id = "c1"

    monkeypatch.setattr(secrets_cmd, "_deps", lambda config: FakeDeps())
    out = CliRunner().invoke(cli, ["-c", str(rc), "secrets", "list"])
    assert out.exit_code == 0, out.output
    assert "[rotation:smtp2go:web]  EMAIL_SERVER_PASSWORD_WEB  — never rotated" in out.output
    assert "[rotation:smtp2go:api]  EMAIL_SERVER_PASSWORD_API  — done 2026-12-01T10:00" in out.output
    assert "[rotation:base64url32:MAGIC_LINK_SECRET_WEB]  MAGIC_LINK_SECRET_WEB" in out.output
