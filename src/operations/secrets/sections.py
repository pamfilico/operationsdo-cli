"""The rotation sections of an rc.

    [rotation:base64url32]          ; standard: the CLI generates the value
    keys  = NEXTAUTH_SECRET
    check = http:/api/auth/session=200, nolog:JWEDecryptionFailed

    [rotation:smtp2go]              ; platform method: operations.do generates it and sets it at SMTP2GO
    keys  = SMTP_PASSWORD, EMAIL_SERVER_PASSWORD

    [rotation:base64url32:MAGIC_LINK_SECRET]   ; a LABEL after the method: one section per secret
    keys  = MAGIC_LINK_SECRET

The section name is either a GENERATOR (standard rotation) or a built-in PLATFORM method, optionally followed
by ``:<label>`` so one rc can declare several secrets of the same method, each rotated on its own (a suite's
NEXTAUTH_SECRET_A and NEXTAUTH_SECRET_B hold different values, so they cannot share a section). The body
names env keys (never values): all of them hold one value today, and all get the new one. No line in
these sections starts with an env key name, so tools that replace the first ``KEY=`` line of a file
cannot hit them. They never reach a container (the env is built from the target section + DEFAULT).
"""

from __future__ import annotations

import configparser
import hashlib
import re
import secrets
from dataclasses import dataclass, field
from pathlib import Path

PREFIX = "rotation:"
#: value generators: name → function. Phase 1 ships one.
GENERATORS = {"base64url32": lambda: secrets.token_urlsafe(32)}   # 43 chars of A-Z a-z 0-9 - _
#: platform methods: the provider holds the real credential; operations.do generates the value.
PLATFORMS = ("smtp2go",)
FIELDS = ("keys", "check", "every")
SAFE_VALUE = re.compile(r"^[A-Za-z0-9_-]+$")
_LINE = re.compile(r"^(\s*)([A-Za-z0-9_]+)(\s*=)")


class RotationError(Exception):
    pass


@dataclass
class Section:
    name: str                      # "rotation:base64url32"
    method: str                    # "standard" | "smtp2go"
    generator: str | None          # "base64url32" for standard, None for a platform
    keys: list[str]
    checks: list[str] = field(default_factory=list)
    every: str | None = None


def fingerprint(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:10]


def _parser(text: str) -> configparser.ConfigParser:
    parser = configparser.ConfigParser(interpolation=None, strict=False)
    parser.optionxform = str          # keep KEY case
    parser.read_string(text)
    return parser


def section_values(text: str, target: str) -> dict[str, str]:
    """The keys written in ``[target]`` itself (no DEFAULT inheritance), as the file has them."""
    values: dict[str, str] = {}
    inside = False
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            inside = stripped == f"[{target}]"
            continue
        if inside and not stripped.startswith(("#", ";")) and "=" in stripped:
            key, value = stripped.split("=", 1)
            values[key.strip()] = value.strip()
    return values


def load_sections(rc_path: Path, target: str) -> list[Section]:
    text = rc_path.read_text(encoding="utf-8")
    parser = _parser(text)
    present = section_values(text, target)
    out: list[Section] = []
    seen: dict[str, str] = {}
    for name in parser.sections():
        if not name.startswith(PREFIX):
            continue
        kind, sep, label = name[len(PREFIX):].partition(":")   # "base64url32:MAGIC_LINK_SECRET" → method, label
        if sep and not label.strip():
            raise RotationError(f"[{name}]: an empty label after the method (write [rotation:{kind}:<label>])")
        if kind in GENERATORS:
            method, generator = "standard", kind
        elif kind in PLATFORMS:
            method, generator = kind, None
        else:
            raise RotationError(f"[{name}]: unknown rotation {kind!r}. Generators: {', '.join(GENERATORS)}; "
                                f"platform methods: {', '.join(PLATFORMS)}.")
        own = dict(parser._sections[name])          # only this section's lines, not [DEFAULT]'s
        unknown = sorted(set(own) - set(FIELDS))
        if unknown:
            raise RotationError(f"[{name}]: unknown field(s) {', '.join(unknown)} (allowed: {', '.join(FIELDS)})")
        keys = [k.strip() for k in (own.get("keys") or "").split(",") if k.strip()]
        if not keys:
            raise RotationError(f"[{name}]: keys = … is required")
        for key in keys:
            if key not in present:
                raise RotationError(f"[{name}]: {key} is not in [{target}]")
            if key in seen:
                raise RotationError(f"{key} is listed in both [{seen[key]}] and [{name}]")
            seen[key] = name
        checks = [c.strip() for c in (own.get("check") or "").split(",") if c.strip()]
        out.append(Section(name, method, generator, keys, checks, (own.get("every") or None)))
    return out


def section_for(sections: list[Section], key: str) -> Section:
    for section in sections:
        if key in section.keys or section.name == key or section.name == PREFIX + key:
            return section
    known = ", ".join(k for s in sections for k in s.keys) or "none"
    raise RotationError(f"{key} is not in any [rotation:…] section. Declared: {known}. Add e.g.\n"
                        f"  [rotation:base64url32]\n  keys = {key}")


def set_in_section(text: str, target: str, values: dict[str, str]) -> str:
    """Replace ``KEY=…`` lines inside ``[target]`` only. Every key must already be there."""
    for value in values.values():
        if not SAFE_VALUE.match(value):
            raise RotationError("refusing a value outside [A-Za-z0-9_-] (it would not survive the env chain)")
    lines = text.splitlines()
    inside = False
    remaining = dict(values)
    for i, line in enumerate(lines):
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            inside = stripped == f"[{target}]"
            continue
        match = _LINE.match(line) if inside else None
        if match and match.group(2) in remaining:
            lines[i] = f"{match.group(2)}={remaining.pop(match.group(2))}"
    if remaining:
        raise RotationError(f"not in [{target}]: {', '.join(sorted(remaining))}")
    return "\n".join(lines) + ("\n" if text.endswith("\n") else "")
