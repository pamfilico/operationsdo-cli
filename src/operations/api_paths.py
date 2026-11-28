"""Where an operations.do endpoint lives — domain namespace first, legacy second.

The operations.do backend groups its routes into domains (`app/domains/`) and mounts each
family TWICE: at the legacy URL it always had, and at a domain-prefixed twin.
`/user/clients/keys/audit` is also `/do/crypto/audit`.

The CLI should ask for the domain URL, because that is the one that says which
part of the backend answers. But a CLI is installed independently of the backend
it talks to — `pip install` from git, on a runner, months apart — so a new CLI
WILL sometimes meet a backend that predates the twin. Asking for the new URL and
falling back on 404 costs one extra request in that case and nothing in the
normal one.

The reverse (old CLI, new backend) needs nothing: the legacy mount is kept
precisely so that it keeps working.
"""

from __future__ import annotations

#: domain path -> the legacy path that still serves the same view.
FALLBACKS: dict[str, str] = {
    "/do/crypto/audit": "/user/clients/keys/audit",
    "/do/crypto/status": "/user/clients/keys/status",
    "/do/crypto/rotate": "/user/clients/keys/rotate",
    "/do/crypto/reencrypt": "/user/clients/keys/reencrypt",
    "/do/crypto/leak-scan": "/user/clients/keys/leak-scan",
}


def candidates(path: str) -> list[str]:
    """The paths to try, in order: the domain URL, then its legacy twin."""
    legacy = FALLBACKS.get(path.split("?")[0])
    if legacy is None:
        return [path]
    return [path, path.replace(path.split("?")[0], legacy, 1)]
