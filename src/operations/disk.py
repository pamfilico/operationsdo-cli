"""Free a droplet's disk without touching anything that runs.

Every deploy downloads new images and leaves the old ones behind. Cleaning by AGE (docker's ``until=``) keeps every
release of the last days, however many there were: a busy week filled a 48 GB disk, and because the clean-up ran only
after a successful deploy, the full disk then blocked its own clean-up.

So the rule is by NUMBER. Per image repository, keep whatever a container uses (running or stopped) and the newest
other one, which is the release before or the one just downloaded. Volumes are never touched here. ``docker rmi``
runs without ``-f``, so docker itself also refuses an image that is in use.
"""

from __future__ import annotations

import re
import shlex

#: Lists the removable ``repository:tag``s. ``$PREFIX`` limits it to one app's images (a shared host).
#: `docker images` prints the newest first. If docker does not answer, nothing is listed.
OLD_IMAGES = r"""
names=$(docker ps -a --format '{{.Image}}') || exit 3
ids=$(docker ps -aq | xargs -r docker inspect --format '{{.Image}}') || exit 3
all=$(docker images --no-trunc --format '{{.Repository}}|{{.Tag}}|{{.ID}}') || exit 3
old=$(printf '%s\n' "$all" | USED="$names $ids" awk -F'|' '
  BEGIN { n = split(ENVIRON["USED"], a, /[ \n]+/); for (i = 1; i <= n; i++) used[a[i]] = 1; p = ENVIRON["PREFIX"] }
  $1 == "" || $1 == "<none>" || $2 == "<none>" { next }
  p != "" && index($1, p) != 1 { next }
  (($1 ":" $2) in used) || ($3 in used) { next }
  !($1 in before) { before[$1] = $3; next }
  $3 != before[$1] { print $1 ":" $2 }')
"""

FREE = "df -Pk / | awk 'NR==2{print $4}'"


def _script(body: str, prefix: str) -> str:
    return f"PREFIX={shlex.quote(prefix)} sh -c {shlex.quote(OLD_IMAGES + body)}"


def list_cmd(prefix: str = "") -> str:
    """Print what :func:`reclaim_cmd` would remove. Changes nothing."""
    return _script("printf '%s\n' \"$old\"", prefix)


def reclaim_cmd(prefix: str = "") -> str:
    """Remove the old images, then print ``free_kb=<before>:<after>``."""
    # Untagged leftovers of a moving tag (`:main`) belong to nobody in particular: only on a box of our own.
    untagged = "" if prefix else "docker image prune -f >/dev/null 2>&1\n"
    return _script(f"b=$({FREE})\n[ -z \"$old\" ] || printf '%s\\n' \"$old\" | xargs -r docker rmi >/dev/null 2>&1\n"
                   f"{untagged}echo \"free_kb=$b:$({FREE})\"", prefix)


def free_gb(output: str | None) -> tuple[float, float] | None:
    """(before, after) in GB from :func:`reclaim_cmd`'s output; ``None`` when it did not say."""
    found = re.search(r"free_kb=(\d+):(\d+)", output or "")
    return (int(found[1]) / 1024 ** 2, int(found[2]) / 1024 ** 2) if found else None
