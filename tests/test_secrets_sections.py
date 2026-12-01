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
