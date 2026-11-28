"""Audit and rotate the encryption keyring of ANY app, over SSH.

``operationsdo crypto`` proper manages the master key of an operations.do install and
talks to that app's own HTTP API. This is the generic counterpart: it drives the
standard operator script a repo ships at ``scripts/crypto_keys.py``, so the same
two commands work for every repo using the versioned keyring.

The contract is deliberately small — a repo is "rotatable by ops" when:

  1. it ships ``scripts/crypto_keys.py`` supporting ``audit --json`` and
     ``rotate [--apply] --json`` (see ``app/services/crypto_audit.py``), and
  2. its rc declares where to run it::

        CRYPTO_TARGETS = budgetapp_backend:/code/scripts/crypto_keys.py
                         invoiceapp_backend:/app/scripts/crypto_keys.py

Why SSH-and-exec rather than an HTTP endpoint like operations.do uses: the
database DSN and the key are already inside that container. Exec'ing there means
neither ever travels, no endpoint has to be built and authenticated per app, and
a suite with two apps on one droplet is just two targets. The census is a tag
read, so it stays honest even when the box holds the wrong key.

    operationsdo -c <rc> -t production crypto audit            # which key is everything on?
    operationsdo -c <rc> -t production crypto audit --verify   # ...and prove a sample decrypts
    operationsdo -c <rc> -t production crypto rotate           # dry run
    operationsdo -c <rc> -t production crypto rotate --apply   # move it all onto the primary key
"""

from __future__ import annotations

import json
import re

import click

DEFAULT_SCRIPT = "scripts/crypto_keys.py"


def targets_from_config(config) -> list[tuple[str, str]]:
    """``[(container, script_path)]`` from the rc's ``CRYPTO_TARGETS``."""
    raw = (config.get("CRYPTO_TARGETS") or "").strip()
    out: list[tuple[str, str]] = []
    for chunk in re.split(r"[,\s]+", raw):
        if not chunk:
            continue
        container, _, script = chunk.partition(":")
        out.append((container, script or DEFAULT_SCRIPT))
    return out


def _extract_json(text: str):
    """Parse the JSON document out of command output that may carry noise.

    Not `json.loads(output)`: application bootstrap prints to stdout in several
    of these apps (`APP_NAME: None` is the one that bit us), so the payload is
    not the whole stream. Find the first brace and decode from there, which also
    tolerates anything trailing.
    """
    start = text.find("{")
    if start == -1:
        raise ValueError(f"no JSON in output: {text.strip()[:300]}")
    return json.JSONDecoder().raw_decode(text[start:])[0]


def _run(ssh, container: str, script: str, args: str):
    command = f"docker exec {container} python {script} {args} --json"
    code, out, err = ssh.run(command, stream=False)
    try:
        return _extract_json(out or "")
    except ValueError as exc:
        raise click.ClickException(
            f"{container}: could not read a result from {script}.\n"
            f"  exit={code}\n  {exc}\n"
            f"  stderr: {(err or '').strip()[:400]}\n"
            "Is the script present in the image and is CRYPTO_TARGETS correct?"
        ) from exc


def _require_targets(config) -> list[tuple[str, str]]:
    targets = targets_from_config(config)
    if not targets:
        raise click.ClickException(
            "This rc declares no CRYPTO_TARGETS, so there is nothing to drive.\n"
            "Add, in the target section:\n"
            "  CRYPTO_TARGETS = <container>:/path/to/scripts/crypto_keys.py ...\n"
            "For an operations.do install use the API-backed `operationsdo crypto audit` "
            "instead (it needs no CRYPTO_TARGETS)."
        )
    return targets


# ── audit ────────────────────────────────────────────────────────────────────

def render_audit(container: str, report: dict) -> bool:
    ok, bad = click.style("✓", fg="green"), click.style("✗", fg="red")
    click.echo()
    click.echo(click.style(f"── {container}", bold=True))
    click.echo(f"   primary: {report['primary_version'] or '(none)'}"
               f"   ring: {', '.join(report['versions_available']) or '(none)'}")
    if report.get("keyring_error"):
        click.echo(click.style(f"   {bad} keyring: {report['keyring_error']}", fg="red"))

    for column in report["columns"]:
        spread = ", ".join(f"{v}:{n}" for v, n in sorted(column["versions"].items()))
        click.echo(f"     {column['column']:46s} {spread or '—'}")

    rotation = report["rotation"]
    if rotation["unreadable_versions"]:
        click.echo(click.style(
            f"   {bad} NO KEY for {', '.join(rotation['unreadable_versions'])} — those "
            "values cannot be read. Put the retired key back on the ring.",
            fg="red", bold=True))
    if rotation["still_on_old_keys"]:
        click.echo(f"   • rotation unfinished: still on "
                   f"{', '.join(rotation['still_on_old_keys'])} — run `crypto rotate --apply`")
    if rotation["legacy_values"]:
        click.echo(f"   • {rotation['legacy_values']} value(s) on the pre-keyring scheme")
    if report["unencrypted"]["values"]:
        click.echo(f"   • {report['unencrypted']['values']} value(s) still PLAINTEXT "
                   "— `crypto rotate --apply` backfills them")
    if rotation["retirable_versions"]:
        click.echo(click.style(
            f"   {ok} safe to retire: {', '.join(rotation['retirable_versions'])}",
            fg="green"))
    if "verify" in report:
        v = report["verify"]
        click.echo(f"   {ok if v['ok'] else bad} sample decrypt: "
                   f"{len(v['samples'])} checked, {len(v['failed'])} failed")
        for failure in v["failed"]:
            click.echo(click.style(f"      {failure['column']} @{failure['version']}: "
                                   f"{failure['error']}", fg="red"))
    for warning in report["warnings"]:
        click.echo(click.style(f"   ! {warning}", fg="yellow"))
    return bool(report["healthy"])


def audit(ctx, verify: bool, as_json: bool) -> None:
    from operations.cli import _open_ssh, _require_config

    config = _require_config(ctx)
    targets = _require_targets(config)

    collected, healthy = {}, True
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        for container, script in targets:
            report = _run(ssh, container, script, "audit --verify" if verify else "audit")
            collected[container] = report
            if not as_json:
                healthy = render_audit(container, report) and healthy
            elif not report["healthy"]:
                healthy = False

    if as_json:
        click.echo(json.dumps(collected, indent=2))
    elif healthy:
        click.echo()
        click.echo(click.style("✓ ", fg="green") + "every value is readable")
    if not healthy:
        raise SystemExit(1)


# ── rotate ───────────────────────────────────────────────────────────────────

def rotate(ctx, apply: bool, as_json: bool, yes: bool) -> None:
    from operations.cli import _open_ssh, _require_config

    config = _require_config(ctx)
    targets = _require_targets(config)

    collected, failed = {}, False
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        # Audit FIRST, always. Re-encrypting while a version is missing from the
        # ring cannot move those rows and should not be attempted blind: the
        # operator needs to know the key is gone BEFORE a run reports failures
        # row by row. The script leaves such rows untouched either way — this
        # just refuses to start.
        for container, script in targets:
            report = _run(ssh, container, script, "audit")
            unreadable = report["rotation"]["unreadable_versions"]
            if unreadable:
                raise click.ClickException(
                    f"{container}: data is encrypted under "
                    f"{', '.join(unreadable)}, which the keyring cannot read.\n"
                    "Put that key back on the ring before rotating — rotating now "
                    "would leave those values stranded on a key nobody has."
                )
            click.echo(f"→ {container}: primary={report['primary_version']}, "
                       f"ring={', '.join(report['versions_available'])}")

        if apply and not yes:
            click.echo()
            click.echo("This re-encrypts every stored credential onto the primary key.")
            click.echo("Each value is verified to decrypt back BEFORE its row is written,")
            click.echo("and rows are committed one at a time, so it is safe to interrupt.")
            click.confirm("Proceed?", abort=True)

        for container, script in targets:
            result = _run(ssh, container, script,
                          "rotate --apply" if apply else "rotate")
            collected[container] = result
            failed = failed or not result["ok"]
            if not as_json:
                verb = "moved" if apply else "would move"
                click.echo()
                click.echo(click.style(f"── {container}", bold=True))
                click.echo(f"   primary: {result['primary']}")
                click.echo(f"   {verb}: {result['moved_count']}"
                           f"   already current: {result['already_current']}")
                for failure in result["failed"]:
                    click.echo(click.style(f"   FAILED {failure['value']}: "
                                           f"{failure['error']}", fg="red"))

    if as_json:
        click.echo(json.dumps(collected, indent=2))
    elif not apply:
        click.echo()
        click.echo("Dry run. Re-run with --apply to write.")
    if failed:
        raise SystemExit(1)


# ── the rotation journal ─────────────────────────────────────────────────────
#
# A key rotation touches four systems that are not one transaction: the local rc,
# a GitLab File variable, the containers, and the databases. So progress is
# RECORDED, and the record is what an unwind reads.
#
# It lives on the DROPLET, next to `.ops-last-good-tag`, not on the laptop: the
# machine that has to recover is not necessarily the machine that started the
# rotation, and a local .bak is no use from anywhere else.

JOURNAL_FILE = ".ops-key-rotation.json"

#: Ordered. The unwind walks these in reverse from whatever was reached.
STEP_RC_EDITED = "rc_edited"
STEP_CI_UPLOADED = "ci_uploaded"
STEP_DEPLOYED = "deployed"
STEP_REENCRYPTED = "reencrypted"
STEPS = (STEP_RC_EDITED, STEP_CI_UPLOADED, STEP_DEPLOYED, STEP_REENCRYPTED)


def _journal_path(config) -> str:
    return f"{config['DEPLOY_PATH']}/{JOURNAL_FILE}"


def read_journal(ssh, config):
    """The in-progress rotation, or None.

    Deliberately NOT `cat … 2>/dev/null || true` (the idiom `read_last_good` uses):
    there, an unreadable file and an absent one are both "no recorded release" and
    that is harmless. Here it is not — treating a journal we merely failed to READ
    as "no rotation in progress" would let a second rotation start on top of a
    half-finished one. So absence is signalled explicitly and anything else raises.
    """
    path = _journal_path(config)
    code, out, err = ssh.run(
        f"if [ -f {path} ]; then cat {path}; else echo __NO_JOURNAL__; fi", stream=False
    )
    if "__NO_JOURNAL__" in (out or ""):
        return None
    try:
        return _extract_json(out or "")
    except ValueError as exc:
        raise click.ClickException(
            f"A rotation journal exists at {path} but could not be read: {exc}\n"
            f"  exit={code} stderr={(err or '').strip()[:200]}\n"
            "Refusing to act blind. Inspect it by hand before continuing."
        ) from exc


def write_journal(ssh, config, journal: dict) -> None:
    """Write the journal atomically, and prove it landed.

    Temp-file-then-`mv` with an echoed sentinel, the idiom `rotate_key` uses for
    authorized_keys: `ssh.run`'s exit code alone is not trustworthy through a pty,
    and a journal that silently failed to write is worse than none at all — the
    unwind would not know how far the rotation got.
    """
    path = _journal_path(config)
    body = json.dumps(journal, indent=2)
    code, out, err = ssh.run(
        f"cat > {path}.new <<'OPS_JOURNAL_EOF'\n{body}\nOPS_JOURNAL_EOF\n"
        f"mv {path}.new {path} && chmod 600 {path} && echo __JOURNAL_WRITTEN__",
        stream=False,
    )
    if "__JOURNAL_WRITTEN__" not in (out or ""):
        raise click.ClickException(
            f"Could not write the rotation journal to {path} (exit {code}). "
            f"stderr: {(err or '').strip()[:200]}\n"
            "Stopping BEFORE changing anything — without the journal an unwind "
            "would not know what to undo."
        )


def clear_journal(ssh, config) -> None:
    ssh.run(f"rm -f {_journal_path(config)}", stream=False)


def _record(ssh, config, journal: dict, step: str) -> None:
    journal.setdefault("steps", [])
    if step not in journal["steps"]:
        journal["steps"].append(step)
    write_journal(ssh, config, journal)


def reached(journal: dict, step: str) -> bool:
    return step in (journal.get("steps") or [])


# ── keyring arithmetic ───────────────────────────────────────────────────────

def parse_ring(spec: str) -> list[str]:
    """'v2:NEW,v1:OLD' -> ['v2:NEW', 'v1:OLD'], order preserved (primary first)."""
    return [chunk.strip() for chunk in (spec or "").split(",") if chunk.strip()]


def ring_versions(spec: str) -> list[str]:
    return [entry.split(":", 1)[0] for entry in parse_ring(spec)]


def next_version(spec: str) -> str:
    """The next `vN` label. Refuses to reuse one already on the ring.

    Reusing a label with different key material is the failure a version census
    cannot see: the ring looks complete and every existing value under that label
    is permanently unreadable.
    """
    versions = ring_versions(spec)
    numeric = [int(v[1:]) for v in versions if re.fullmatch(r"v\d+", v)]
    if not numeric:
        raise click.ClickException(
            f"Cannot derive the next version from {', '.join(versions) or 'an empty ring'}. "
            "Pass --new-version explicitly."
        )
    return f"v{max(numeric) + 1}"


# ── retiring a key ───────────────────────────────────────────────────────────
#
# Narrowing the ring is the ONLY genuinely dangerous move in this system, and
# until now nothing refused it: an operator could edit the rc, `operationsdo deploy`, and
# make a database unreadable with no check anywhere in the path.
#
# Two independent things must be clear before a key can go:
#
#   1. the LIVE data — no row is still encrypted under it (the census)
#   2. the BACKUPS — no retained dump still needs it to be restorable
#
# (2) is the one that bites on a weekly schedule. The live database moves onto
# the new key within minutes; a dump taken last month is frozen on whatever key
# was primary then, and destroying that key quietly turns the backup into noise.
# `operationsdo do databases backup` records the versions found in each dump for exactly this.


def backups_needing(version: str, root: str = "backups") -> list[dict]:
    """Retained backups that still require ``version`` to be restorable.

    Reads the `encryption` block `operationsdo do databases backup` writes into each manifest. A
    manifest that predates that block, or one from a custom-format-only run, is
    reported as UNKNOWN rather than assumed safe — "we did not look" and "there
    is nothing there" must never be the same answer to "may I destroy this key".
    """
    from pathlib import Path

    found = []
    base = Path(root).expanduser()
    if not base.exists():
        return found
    for manifest_path in sorted(base.glob("*/*/*/manifest.json")):
        try:
            manifest = json.loads(manifest_path.read_text())
        except (OSError, ValueError):
            continue
        encryption = manifest.get("encryption")
        if not encryption or not encryption.get("scanned"):
            found.append({"dir": str(manifest_path.parent),
                          "when": manifest.get("started_at", "?"),
                          "why": "key versions were never recorded for this backup"})
            continue
        if version in (encryption.get("key_versions") or {}):
            count = encryption["key_versions"][version]
            found.append({"dir": str(manifest_path.parent),
                          "when": manifest.get("started_at", "?"),
                          "why": f"holds {count} value(s) encrypted under {version}"})
    return found


def api_report(ctx, config) -> dict:
    """The operations.do HTTP census, in the shape THIS module speaks.

    operations.do declares no ``CRYPTO_TARGETS`` — it has an endpoint instead, and
    that endpoint answers a richer question (the NextAuth-secret verdict, the
    client payload chain) so it is not going away. But it names the same two facts
    differently, which is why `retire-key` used to refuse to run at all on the one
    install the command was written for:

        primary_master_version     -> primary_version
        master_versions_available  -> versions_available

    Normalising here rather than branching the policy keeps ONE definition of "is
    this key still in use". A second copy of that logic is how the two paths end
    up disagreeing about whether a key is safe to destroy.
    """
    from operations.commands.client_sync import _api_base, _headers
    from operations.commands.crypto_keys import _fleet_token, _get_domain_first

    base = _api_base(config, None)
    data = _get_domain_first(
        base, "/do/crypto/audit", _headers(config, _fleet_token(config, None)),
        timeout=60).json()["data"]
    return {
        "primary_version": data.get("primary_master_version"),
        "versions_available": data.get("master_versions_available", []),
        "columns": data.get("columns", []),
        "keyring_error": data.get("keyring_error"),
    }


def blockers_for(label: str, report: dict, version: str) -> list[str]:
    """Why `version` cannot be dropped, according to one census."""
    out = []
    if report["primary_version"] == version:
        out.append(
            f"{label}: {version} is the PRIMARY key — every new value is "
            "being written under it right now.")
    in_use = {v for column in report["columns"] for v in column["versions"]}
    if version in in_use:
        counts = ", ".join(
            f"{c['column']}={c['versions'][version]}"
            for c in report["columns"] if version in c["versions"])
        out.append(f"{label}: still holds live values on {version} ({counts})")
    return out


def retire_key(ctx, version: str, backups_root: str, ignore_backups: bool,
               yes: bool) -> None:
    """Refuse, or explain, before a key version is dropped from the ring.

    This command deliberately does NOT edit the rc. It answers the one question
    that has to be answered first — "is anything still behind this key?" — and
    leaves the edit to a human who has read the answer. The dangerous step is
    cheap to do and impossible to undo; the check is the valuable part.
    """
    from operations.cli import _open_ssh, _require_config

    config = _require_config(ctx)
    targets = targets_from_config(config)

    blockers, rings = [], {}
    if targets:
        with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
            for container, script in targets:
                rings[container] = _run(ssh, container, script, "audit")
    else:
        # An operations.do install. Not an error: it answers this over HTTP.
        rings["operations.do"] = api_report(ctx, config)

    for label, report in rings.items():
        blockers.extend(blockers_for(label, report, version))

    click.echo()
    for container, report in rings.items():
        click.echo(f"  {container}: primary={report['primary_version']}  "
                   f"ring={', '.join(report['versions_available'])}")

    stale_backups = [] if ignore_backups else backups_needing(version, backups_root)
    if stale_backups:
        click.echo()
        click.echo(f"  {len(stale_backups)} retained backup(s) still need {version}:")
        for row in stale_backups[:10]:
            click.echo(f"    {row['when'][:19]}  {row['why']}")
        if len(stale_backups) > 10:
            click.echo(f"    ... and {len(stale_backups) - 10} more")
        blockers.append(
            f"{len(stale_backups)} retained backup(s) would become unrestorable. "
            "Delete or re-key those backups first, or pass --ignore-backups if you "
            "accept losing them.")

    click.echo()
    if blockers:
        for line in blockers:
            click.echo(click.style(f"  ✗ {line}", fg="red"))
        raise click.ClickException(
            f"{version} is NOT safe to retire. Nothing has been changed.\n"
            "A wide keyring costs nothing; a narrow one is how this becomes an incident."
        )

    click.echo(click.style("  ✓ ", fg="green") +
               f"{version} holds no live values and no retained backup needs it.")
    click.echo()
    click.echo("Safe to retire. This command does not edit anything — do it deliberately:")
    if targets:
        # The ring lives in the rc, which the deploy rewrites into the remote env.
        #
        # The variable was hardcoded as FINSUITE_ENCRYPTION_KEYS here — the name
        # from the repo this command was first written against. Every other repo
        # was told to edit a variable it does not have, in the one procedure where
        # editing the wrong thing costs a database.
        key_env = config.get("CRYPTO_KEY_ENV") or "OPS_ENCRYPTION_KEYS"
        click.echo(f"  1. remove ',{version}:<KEY>' from {key_env} in the rc"
                   "  (set CRYPTO_KEY_ENV in the rc if that is not its name here)")
        click.echo("  2. operationsdo gitlab upsert-var")
        click.echo("  3. operationsdo -c $RC -t production deploy --registry --rollout --skip-preflight")
        click.echo("  4. operationsdo -c $RC -t production crypto audit --verify")
    else:
        # An operations.do install keeps the ring in a FILE outside DEPLOY_PATH,
        # precisely so a deploy cannot touch it — so there is no rc var to edit and
        # `upsert-var` is the wrong tool.
        click.echo(f"  1. operationsdo crypto install-master --key '<remaining ring, without {version}>'")
        click.echo("     (it rewrites /etc/operationsdo/master.key and proves the mount)")
        click.echo("  2. operationsdo -c $RC -t production deploy --registry --rollout --skip-preflight")
        click.echo("  3. operationsdo -c $RC -t production crypto audit --verify")
    click.echo()
    click.echo(f"Keep the {version} key material in 1Password regardless — it is what "
               "makes an archived dump readable.")
