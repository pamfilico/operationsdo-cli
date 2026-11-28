"""``operationsdo crypto rotate-key`` — the whole rotation, journalled and reversible.

A rotation touches four things that are not one transaction: the rc on a laptop,
a GitLab File CI/CD variable, the containers on a droplet, and one database per
app. Nothing can make that atomic. What it CAN do is hold one invariant:

    The ring is always a SUPERSET of the key versions present in the data.
    Widen before writing. Narrow only once the census proves nothing is behind
    the key -- forward and backward alike.

Hold that and the database is never unreadable, at any interruption point, in
either direction. Every refusal in this module exists to keep it true.

Two consequences that shape the whole design:

* **The safe resting place for a failed rotation is the WIDE ring**, not the
  pre-rotation one. So an unwind that cannot finish STOPS rather than pressing on
  to narrow the ring. A stalled rotation with both keys live is a tidy-up; a
  narrow ring with data behind the missing key is an incident.
* **Retiring the old key is NOT part of this command.** It is the one step with
  no upside and a real downside, it is never urgent, and coupling it here would
  end an unattended run with an unreadable database. ``operationsdo crypto retire-key``
  does it, deliberately, after the census agrees.

The journal holds NO key material. It does not need to: the pre-rotation ring is
the current ring minus the entry this run added, so an unwind reconstructs it
rather than storing it.
"""

from __future__ import annotations

import json
import secrets
import base64
from datetime import datetime, timezone
from pathlib import Path

import click

from operations.commands import crypto_app

#: Ordered. Each means "this much is done AND durably recorded".
INIT = "INIT"
ESCROWED = "ESCROWED"
RC_EDITED = "RC_EDITED"
CI_UPLOADED = "CI_UPLOADED"
DEPLOYED = "DEPLOYED"
REENCRYPTED = "REENCRYPTED"
VERIFIED = "VERIFIED"
ORDER = [INIT, ESCROWED, RC_EDITED, CI_UPLOADED, DEPLOYED, REENCRYPTED, VERIFIED]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _fingerprint(value: str) -> str:
    """sha256[:10] — enough to tell two keys apart, useless for using one."""
    import hashlib
    return hashlib.sha256(value.encode()).hexdigest()[:10]


def generate_key() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")


def _key_var(config) -> str:
    """The rc variables that hold the keyring, as written (comma- or space-separated).

    A monorepo carries the same ring once per app, suffixed
    (``FINSUITE_ENCRYPTION_KEYS_INVOICEAPP``, ``…_BUDGETAPP``) beside the bare one, so
    a shared shell or a test run never hands one app the other's keys. Every listed
    variable is widened and narrowed together; the FIRST is the one the ring is read from.
    """
    name = (config.get("CRYPTO_KEY_VAR") or "").strip()
    if not name:
        raise click.ClickException(
            "This rc does not say which variable holds the keyring.\n"
            "Add to the target section, e.g.:\n"
            "  CRYPTO_KEY_VAR=FINSUITE_ENCRYPTION_KEYS\n"
            "or, one copy per app: "
            "CRYPTO_KEY_VAR=FINSUITE_ENCRYPTION_KEYS,FINSUITE_ENCRYPTION_KEYS_INVOICEAPP,…"
        )
    return name


def _key_vars(key_var: str) -> list[str]:
    """``"A,B C"`` → ``["A", "B", "C"]``; the first is where the ring is read from."""
    return [v for v in key_var.replace(",", " ").split() if v]


def _ring_of(config, key_var: str) -> str:
    """The ring, read from the first listed variable; every other listed variable must
    carry the SAME ring — a drifted copy is how one app ends up on a key the other
    cannot read, so it is refused before anything is rotated."""
    names = _key_vars(key_var)
    first = names[0]
    ring = (config.get(first) or "").strip()
    if not ring:
        raise click.ClickException(f"{first} is empty or missing in this rc.")
    for other in names[1:]:
        if (config.get(other) or "").strip() != ring:
            raise click.ClickException(
                f"{other} does not carry the same keyring as {first}. The per-app copies "
                "must be identical before a rotation; align them in the rc first."
            )
    return ring


def _drop_version(ring: str, version: str) -> str:
    """The ring without ``version`` — how the pre-rotation ring is reconstructed.

    Reconstructed rather than stored, so the journal never holds key material.
    """
    kept = [e for e in crypto_app.parse_ring(ring)
            if e.split(":", 1)[0] != version]
    if not kept:
        raise click.ClickException(
            f"Removing {version} would leave an EMPTY keyring. Refusing.")
    return ",".join(kept)


def _audit_all(ssh, targets) -> dict:
    return {container: crypto_app._run(ssh, container, script, "audit")
            for container, script in targets}


def _primaries(reports: dict) -> dict:
    return {c: r["primary_version"] for c, r in reports.items()}


def _rows_on(reports: dict, version: str) -> int:
    return sum(
        column["versions"].get(version, 0)
        for report in reports.values() for column in report["columns"]
    )


# ── the phases ───────────────────────────────────────────────────────────────
#
# Each takes the journal, does one thing, and records it. Split so `--resume`
# can skip what is already done and `--rollback` can undo it in reverse.

def _phase_rc_edit(ctx, journal, rc_path, target, key_var, new_entry) -> None:
    """Widen the ring in the rc. A byte backup is taken FIRST."""
    import time

    from operations.commands.rotate_env import replace_keys_in_rc

    backup = rc_path.with_name(f"{rc_path.name}.bak.{int(time.time())}")
    backup.write_text(rc_path.read_text())
    journal["rc_backup"] = str(backup)
    click.echo(f"  rc backed up -> {backup.name}")

    from operations.config import load_config
    current = _ring_of(load_config(rc_path, target), key_var)
    widened = f"{new_entry},{current}"
    replace_keys_in_rc(rc_path, target, {name: widened for name in _key_vars(key_var)})
    click.echo(f"  {', '.join(_key_vars(key_var))}: widened to {journal['to_version']},"
               f"{','.join(crypto_app.ring_versions(current))}")


def _phase_ci_upload(ctx, config, rc_path) -> None:
    """Upload the rc and PROVE the remote copy matches, byte for byte."""
    from operations.commands.rotate_env import upload_rc_and_verify
    upload_rc_and_verify(rc_path, config, dry_run=ctx.obj["dry_run"])


def _phase_deploy(ctx, rc_path, target) -> None:
    from operations.cli import _open_ssh
    from operations.commands import deploy as _deploy
    from operations.config import load_config

    fresh = load_config(rc_path, target)
    with _open_ssh(fresh, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        _deploy.run(ssh, fresh, registry_mode=True, pull_images=True,
                    rollout_mode=True, tag="latest")


def _assert_primary_is(reports: dict, expected: str) -> None:
    """The gate that matters most, and the one no runbook can enforce.

    A deploy can succeed while the containers keep the PREVIOUS keyring — and
    then the re-encryption is a silent no-op that reports success, or worse,
    with a misordered ring it rewrites every row onto the OLDER key. Every check
    downstream would still be green.
    """
    wrong = {c: v for c, v in _primaries(reports).items() if v != expected}
    if wrong:
        raise click.ClickException(
            "The containers are NOT using the new key yet: "
            + ", ".join(f"{c} is on {v}" for c, v in wrong.items())
            + f" (expected {expected}).\n"
            "Re-encrypting now would write every value back under the OLD key "
            "while every check reported success. Refusing.\n"
            "The keyring is read from the environment, so the containers must be "
            "recreated — check the deploy actually replaced them."
        )


# ── the unwind ───────────────────────────────────────────────────────────────
#
# ONE rule: data first, then config. Never narrow the ring before the rows behind
# it have moved off. And if the data cannot be moved, STOP — a wide ring costs
# nothing and is the safe place to stand.

def unwind(ctx, journal, rc_path, target, key_var) -> None:
    from operations.cli import _open_ssh, _require_config
    from operations.commands.rotate_env import upload_rc_and_verify
    from operations.config import load_config

    config = _require_config(ctx)
    targets = crypto_app._require_targets(config)
    state = journal.get("state", INIT)
    old_version, new_version = journal["from_version"], journal["to_version"]

    click.echo(click.style(f"\nUnwinding from {state}…", bold=True))

    # 1. DATA FIRST — only if any row actually moved.
    if ORDER.index(state) >= ORDER.index(REENCRYPTED):
        click.echo(f"  moving values back onto {old_version} "
                   "(the ring still carries both keys)")
        with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
            for container, script in targets:
                result = crypto_app._run(
                    ssh, container, script,
                    f"rotate --apply --to-version {old_version} --i-am-moving-backwards")
                if not result.get("ok"):
                    _stalled(ctx, journal, config,
                             f"{container}: could not move values back "
                             f"({result.get('error') or result.get('failed')})")
                click.echo(f"    {container}: moved {result['moved_count']} back")

            remaining = _rows_on(_audit_all(ssh, targets), new_version)
        if remaining:
            _stalled(ctx, journal, config,
                     f"{remaining} value(s) are still on {new_version} after the "
                     "backwards rotation.")

    # 2. CONFIG — safe now that nothing is behind the new key.
    if ORDER.index(state) >= ORDER.index(RC_EDITED):
        backup = journal.get("rc_backup")
        if backup and Path(backup).exists():
            rc_path.write_text(Path(backup).read_text())
            click.echo(f"  rc restored from {Path(backup).name}")
        else:
            # Reconstruct: the pre-rotation ring is this one minus what we added.
            # Works from any machine, which the local .bak does not.
            from operations.commands.rotate_env import replace_keys_in_rc
            ring = _ring_of(load_config(rc_path, target), key_var)
            narrowed = _drop_version(ring, new_version)
            replace_keys_in_rc(rc_path, target,
                               {name: narrowed for name in _key_vars(key_var)})
            click.echo(f"  rc narrowed back (dropped {new_version})")

    if ORDER.index(state) >= ORDER.index(CI_UPLOADED):
        upload_rc_and_verify(rc_path, _require_config(ctx), dry_run=ctx.obj["dry_run"])

    if ORDER.index(state) >= ORDER.index(DEPLOYED):
        _phase_deploy(ctx, rc_path, target)
        with _open_ssh(_require_config(ctx), ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
            _assert_primary_is(_audit_all(ssh, targets), old_version)

    with _open_ssh(_require_config(ctx), ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        crypto_app.clear_journal(ssh, config)
    click.echo(click.style("\n✓ ", fg="green")
               + f"unwound — back on {old_version}, nothing lost.")


def _stalled(ctx, journal, config, reason: str):
    """Stop with the ring WIDE. The correct place to stand, not a failure to fix.

    Modelled on rollout.py's "the rollback ALSO failed" branch, but with the
    opposite conclusion: there, service is down and something must be done; here,
    both keys are live, every value is readable, and the worst thing an operator
    could do next is narrow the ring to tidy up.
    """
    from operations.cli import _open_ssh

    journal["unwind_failed"] = True
    journal["failure"] = reason
    journal["updated_at"] = _now()
    try:
        with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
            crypto_app.write_journal(ssh, config, journal)
    except Exception:                       # noqa: BLE001 - the message matters more
        pass

    raise click.ClickException(
        f"The rotation could not be unwound: {reason}\n\n"
        "  BOTH KEYS ARE STILL ON THE RING, so every value is readable and both\n"
        "  apps are serving. Nothing is lost.\n\n"
        f"  DO NOT remove either key from the keyring. A wide ring costs nothing;\n"
        "  a narrow one is how this becomes an incident.\n\n"
        "  Next:\n"
        "    operationsdo -c $RC -t production crypto audit --verify\n"
        "    operationsdo -c $RC -t production crypto rotate-key --rollback   # retry\n"
        "    operationsdo -c $RC -t production crypto rotate-key --resume     # or go forward"
    )


# ── the forward run ──────────────────────────────────────────────────────────

def run(ctx, new_key: str | None, new_version: str | None, yes: bool,
        resume: bool, rollback: bool, key_saved: bool) -> None:
    from operations.cli import _open_ssh, _require_config
    from operations.config import find_config, load_config

    config = _require_config(ctx)
    targets = crypto_app._require_targets(config)
    key_var = _key_var(config)
    target = ctx.obj.get("target", "production")
    rc_path = Path(find_config(ctx.obj.get("config_path"), target))
    dry = ctx.obj["dry_run"]

    with _open_ssh(config, dry, ctx.obj["verbose"]) as ssh:
        existing = crypto_app.read_journal(ssh, config)

    if rollback:
        if not existing:
            raise click.ClickException("No rotation journal — nothing to unwind.")
        return unwind(ctx, existing, rc_path, target, key_var)

    if existing and not resume:
        raise click.ClickException(
            f"A rotation is already in progress (state={existing.get('state')}, "
            f"{existing['from_version']} -> {existing['to_version']}).\n"
            "  --resume    continue it\n"
            "  --rollback  unwind it\n"
            "Starting a second rotation on top of an unfinished one is how a ring "
            "ends up narrower than the data."
        )

    # ── preflight: read the world before changing any of it ──────────────────
    with _open_ssh(config, dry, ctx.obj["verbose"]) as ssh:
        reports = _audit_all(ssh, targets)

    for container, report in reports.items():
        unreadable = report["rotation"]["unreadable_versions"]
        if unreadable:
            raise click.ClickException(
                f"{container}: values are encrypted under {', '.join(unreadable)}, "
                "which the keyring cannot read. Fix that before rotating.")
        click.echo(f"  {container}: primary={report['primary_version']}  "
                   f"ring={', '.join(report['versions_available'])}")

    journal = existing or {}
    if not existing:
        ring = _ring_of(config, key_var)
        from_version = crypto_app.parse_ring(ring)[0].split(":", 1)[0]
        to_version = new_version or crypto_app.next_version(ring)

        # Closes the silent one-way door: a label reused with different key
        # material leaves a ring that looks perfect while every value under it is
        # permanently unreadable. Nothing downstream can detect that, so it is
        # refused here, before the label exists anywhere.
        in_data = {v for r in reports.values()
                   for c in r["columns"] for v in c["versions"]}
        if to_version in crypto_app.ring_versions(ring) or to_version in in_data:
            raise click.ClickException(
                f"{to_version} is already in use (on the ring, or present in the "
                "data). Re-issuing a version label with different key material "
                "makes every existing value under it permanently unreadable, and "
                "no census can see it. Pick the next unused number.")

        journal = {
            "run_id": f"{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}-{secrets.token_hex(3)}",
            "started_at": _now(), "rc": rc_path.name, "target": target,
            "key_var": key_var, "from_version": from_version,
            "to_version": to_version, "targets": [c for c, _ in targets],
            "state": INIT, "history": [], "unwind_failed": False, "failure": None,
        }

    from_version, to_version = journal["from_version"], journal["to_version"]
    click.echo(f"\nRotating {from_version} -> {to_version}")

    def _advance(state: str, detail=None) -> None:
        journal["state"] = state
        journal["updated_at"] = _now()
        journal.setdefault("history", []).append(
            {"at": _now(), "state": state, "ok": True, "detail": detail})
        with _open_ssh(config, dry, ctx.obj["verbose"]) as ssh:
            crypto_app.write_journal(ssh, config, journal)

    def _done(state: str) -> bool:
        return ORDER.index(journal.get("state", INIT)) >= ORDER.index(state)

    # ── ESCROWED — before ANY row can move ───────────────────────────────────
    if not _done(ESCROWED):
        key = new_key or generate_key()
        journal["fingerprints"] = {to_version: _fingerprint(key)}
        click.echo()
        click.echo(click.style(f"  NEW KEY ({to_version}):", bold=True) + f"  {to_version}:{key}")
        click.echo(f"  fingerprint: {journal['fingerprints'][to_version]}")
        click.echo()
        click.echo("  Put it in 1Password and in the offline key backup NOW.")
        click.echo("  Once values are re-encrypted under it, losing it is the one")
        click.echo("  thing nothing in this system can recover from.")
        if not key_saved and not yes:
            click.confirm("  Saved?", abort=True)
        # The key is held in a LOCAL variable and nowhere else. It must never enter
        # `journal`: _advance() writes that straight to the droplet, so assigning
        # it first and popping it afterwards — which this did — puts the key in
        # /opt/finsuite/.ops-key-rotation.json on disk, which is precisely the
        # thing the encryption protects against.
        _advance(ESCROWED)
        new_entry = f"{to_version}:{key}"
    else:
        if not new_key:
            raise click.ClickException(
                f"Resuming past ESCROWED needs the {to_version} key again "
                "(it is never written to the journal). Pass --key.")
        new_entry = f"{to_version}:{new_key}"

    if not _done(RC_EDITED):
        _phase_rc_edit(ctx, journal, rc_path, target, key_var, new_entry)
        _advance(RC_EDITED)

    if not _done(CI_UPLOADED):
        _phase_ci_upload(ctx, load_config(rc_path, target), rc_path)
        _advance(CI_UPLOADED)

    try:
        if not _done(DEPLOYED):
            _phase_deploy(ctx, rc_path, target)
            with _open_ssh(load_config(rc_path, target), dry, ctx.obj["verbose"]) as ssh:
                _assert_primary_is(_audit_all(ssh, targets), to_version)
            _advance(DEPLOYED)

        if not _done(REENCRYPTED):
            fresh = load_config(rc_path, target)
            with _open_ssh(fresh, dry, ctx.obj["verbose"]) as ssh:
                moved = {}
                for container, script in targets:
                    result = crypto_app._run(ssh, container, script, "rotate --apply")
                    if not result.get("ok"):
                        raise click.ClickException(
                            f"{container}: re-encryption failed — "
                            f"{result.get('error') or result.get('failed')}")
                    moved[container] = result["moved_count"]
                    click.echo(f"  {container}: moved {result['moved_count']}")
            _advance(REENCRYPTED, {"moved": moved})

        if not _done(VERIFIED):
            fresh = load_config(rc_path, target)
            with _open_ssh(fresh, dry, ctx.obj["verbose"]) as ssh:
                final = {c: crypto_app._run(ssh, c, s, "audit --verify")
                         for c, s in targets}
            left = _rows_on(final, from_version)
            if left:
                raise click.ClickException(
                    f"{left} value(s) are still on {from_version} after re-encrypting. "
                    "Re-run with --resume.")
            for container, report in final.items():
                if not report["healthy"]:
                    raise click.ClickException(
                        f"{container} is not healthy after the rotation: "
                        f"{report['warnings']}")
            _advance(VERIFIED, {"rows_left_on_old": 0})
    except click.ClickException as exc:
        click.echo(click.style(f"\n✗ {exc.format_message()}", fg="red"))
        unwind(ctx, journal, rc_path, target, key_var)
        raise click.ClickException("Rotation failed and was unwound. Nothing lost.")

    with _open_ssh(config, dry, ctx.obj["verbose"]) as ssh:
        crypto_app.clear_journal(ssh, config)

    click.echo()
    click.echo(click.style("✓ ", fg="green") + f"rotated to {to_version}. "
               f"Every value is on {to_version} and verified.")
    click.echo()
    click.echo(f"  {from_version} is STILL ON THE RING, deliberately — it is what makes "
               "an\n  archived database dump readable, and the rollback if anything "
               "surfaces later.")
    click.echo(f"  Retire it separately, when the census and the backups agree:")
    click.echo(f"      operationsdo -c $RC -t production crypto retire-key {from_version}")
