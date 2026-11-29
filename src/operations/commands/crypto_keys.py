"""``operationsdo crypto`` — the master key for an operations.do install.

Where the master key lives, and why it is a file
------------------------------------------------
Not in the rc, and not in the environment.

``operationsdo stack deploy`` rewrites the remote env file wholesale from the rc's target
section, so a key added to the environment is erased by the next deploy. And the
rc itself is shipped to GitLab as a File CI/CD variable — which makes it the one
place the master key must never be, because the rc files it protects are heading
to GitLab too.

So it is a file on the droplet, outside ``DEPLOY_PATH``, mode 0400, mounted
read-only into the containers that need it. Deploys cannot touch it, GitLab
never sees it, and it is not on anyone's laptop.

    operationsdo crypto new-key                    # generate; goes straight to 1Password
    operationsdo crypto install-master --key ...   # write it to the droplet and verify
    operationsdo crypto status                     # what is installed, and does it work

What this protects and what it does not: a stolen database dump, a backup, a
read replica, SQL injection, a leaked repo copy — all yield ciphertext. Someone
with root on the droplet reads the key like the application does. That is not a
gap this command can close; it is why rotation matters.
"""

from __future__ import annotations

import base64
import secrets

import click

#: Where the key lives on the droplet. Outside DEPLOY_PATH on purpose — that is
#: the whole reason a deploy cannot clobber it.
DEFAULT_KEY_PATH = "/etc/operationsdo/master.key"

#: An rc's ``OPERATIONS_API_KEY`` is normally scoped to ONE client — that is the
#: point of it, and it is why every fleet-wide crypto call against a project rc
#: came back 403. The census is fleet-wide by nature: it counts key versions
#: across every client's encrypted columns, so it needs a credential with
#: ``clients:read``. Rather than widen the per-client key (which would hand every
#: project's CI the whole fleet), the rc may carry a SECOND, clearly-named one.
FLEET_KEY = "OPERATIONS_FLEET_API_KEY"


def _fleet_token(config, token: str | None) -> str | None:
    """Explicit --token, else the rc's fleet key, else whatever _headers finds."""
    return token or config.get(FLEET_KEY) or None


def _generate() -> str:
    return base64.urlsafe_b64encode(secrets.token_bytes(32)).decode("ascii")


@click.group("crypto")
def crypto_group():
    """Manage the master encryption key for an operations.do install."""


@crypto_group.command("new-key")
@click.option("--version", "-v", "version", default="v1", show_default=True,
              help="Key version label. Bump it when rotating (v1 -> v2).")
@click.option("--quiet", is_flag=True, help="Print only the key line.")
def new_key(version, quiet):
    """Generate a master key. It is printed once and stored nowhere.

    Put it in 1Password before you do anything else — there is no second copy,
    and nothing here writes it to disk.
    """
    key = _generate()
    entry = f"{version}:{key}"
    if quiet:
        click.echo(entry)
        return

    click.echo(entry)
    click.echo()
    click.echo(click.style("Store this in 1Password NOW.", fg="yellow", bold=True))
    click.echo("Nothing wrote it to disk, and it cannot be regenerated — every")
    click.echo("client rc encrypted under it becomes unreadable if it is lost.")
    click.echo()
    click.echo("Suggested entry:")
    click.echo("  title    operations.do — master encryption key")
    click.echo(f"  key      {entry}")
    click.echo(f"  path     {DEFAULT_KEY_PATH} on the operationsdo droplet")
    click.echo("  recover  python recover_rc.py --master-key '<key>' "
               "--dump ops.sql --client <slug>")
    click.echo()
    click.echo("The recovery command belongs in the entry too. A key with no")
    click.echo("rehearsed procedure beside it is how people find out at 3am that")
    click.echo("they cannot actually use it.")


def _get_domain_first(base: str, path: str, headers: dict, timeout: int):
    """GET the domain-namespaced URL, falling back to its legacy twin on 404.

    The backend serves both; the domain URL is the one worth asking for because
    it names the owner. The fallback exists because a CLI is installed
    independently of the backend it talks to, so a new CLI will sometimes meet a
    backend that predates the twin. See operations/api_paths.py.
    """
    import requests

    from operations.api_paths import candidates

    last = None
    for candidate in candidates(path):
        resp = requests.get(f"{base}{candidate}", headers=headers, timeout=timeout)
        if resp.status_code != 404:
            resp.raise_for_status()
            return resp
        last = resp
    last.raise_for_status()


def _versions_in_use(ctx, config, token=None, api_url=None) -> set[str]:
    """Which master key versions currently have data encrypted under them.

    Asked of the backend rather than inferred, because the database is the only
    thing that knows. A version absent here is safe to retire; a version present
    here is not, whatever anyone remembers about the last rotation.
    """
    import requests

    from operations.commands.client_sync import _api_base, _headers

    base = _api_base(config, api_url)
    resp = _get_domain_first(
        base, "/do/crypto/audit", _headers(config, _fleet_token(config, token)),
        timeout=30)
    data = resp.json()["data"]
    in_use: set[str] = set()
    for column in data["columns"]:
        in_use.update(v for v in column["versions"] if v != "legacy")
    return in_use


@crypto_group.command("install-master")
@click.option("--key", "key_spec", required=True,
              help="'v1:KEY', or 'v2:NEW,v1:OLD' while rotating.")
@click.option("--path", default=DEFAULT_KEY_PATH, show_default=True)
@click.option("--container", "containers", multiple=True,
              default=("operationsdo_backend", "operationsdo_worker"), show_default=True,
              help="Containers to verify the mount in (repeatable).")
@click.option("--owner-uid", default=None, type=int,
              help="uid that must be able to read the key (default: detected from "
                   "the first container).")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--token", default=None,
              help="Credential for the preflight check. Needed because the rc's own "
                   "OPERATIONS_API_KEY is often scoped to a single client and cannot "
                   "read the fleet-wide audit.")
@click.option("--api-url", "api_url", default=None, help="Backend to ask.")
@click.option("--force", is_flag=True,
              help="Install even if the new ring drops a key version that still "
                   "has data behind it. This makes that data unreadable.")
@click.option("--skip-preflight", is_flag=True,
              help="Do not ask the backend which versions are in use. Only for "
                   "a first install, or a backend that is down.")
@click.pass_context
def install_master(ctx, key_spec, path, containers, owner_uid, yes, token,
                   api_url, force, skip_preflight):
    """Write the master key to the droplet and prove the app can read it.

    The verification is the point. Writing a file is easy to get right and easy
    to get subtly wrong — a missing volume mount, a mode the app user cannot
    read — and both failures look identical from outside: backups that cannot be
    decrypted, discovered later.
    """
    from operations.cli import _open_ssh, _require_config

    config = _require_config(ctx)

    # Ask the RUNNING system which versions still have data behind them, before
    # replacing the file that is the only way to read it.
    #
    # This is the check that turns the one unrecoverable mistake in this system
    # — installing 'v3:NEW' alone while rows are still wrapped by v2 — into a
    # refusal. The ring must carry the old version until the re-wrap finishes;
    # dropping it early is silent, and by the time a read fails the old key may
    # already be gone from 1Password.
    if not skip_preflight:
        try:
            in_use = _versions_in_use(ctx, config, token, api_url)
        except Exception as exc:
            click.echo(click.style(
                f"! could not check which key versions are in use: {exc}\n"
                "  Continuing — but if this is not a first install, verify with "
                "`operationsdo crypto audit` before retiring anything.", fg="yellow"))
        else:
            proposed = {
                chunk.split(":", 1)[0].strip()
                for chunk in key_spec.split(",") if ":" in chunk
            }
            dropped = sorted(in_use - proposed)
            if dropped:
                message = (
                    f"The new ring drops {', '.join(dropped)}, which still "
                    f"encrypts live data.\n"
                    f"  in use:   {', '.join(sorted(in_use))}\n"
                    f"  proposed: {', '.join(sorted(proposed))}\n"
                    "Keep the old version on the ring until `operationsdo crypto audit` "
                    "reports it retirable:\n"
                    f"  --key '{key_spec},{dropped[0]}:<OLD KEY>'"
                )
                if not force:
                    raise click.ClickException(
                        message + "\n\nRefusing. Pass --force only if you accept "
                        "that this data becomes permanently unreadable."
                    )
                click.echo(click.style("! " + message, fg="red", bold=True))
                click.confirm("Install anyway and lose that data?", abort=True)
            else:
                click.echo(f"→ preflight: versions in use "
                           f"({', '.join(sorted(in_use)) or 'none'}) are all on the new ring")

    if not yes:
        click.echo(f"Write the master key to {path} on {config['DROPLET_IP']} (mode 0400).")
        click.echo("An existing key at that path will be replaced — if clients are")
        click.echo("encrypted under it and it is not in the new keyring, their rc")
        click.echo("becomes unreadable.")
        click.confirm("Proceed?", abort=True)

    directory = path.rsplit("/", 1)[0] or "/"

    # SSHConnection is a context manager and run() returns (code, out, err);
    # it is not connected until entered.
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        # Written via a heredoc with the delimiter quoted, so the key never
        # appears in the remote shell's argv or its history.
        # The containers run as a NON-ROOT user, so a root-owned 0400 file is
        # unreadable to the application — the mount is present, the env var is
        # set, and every read fails with EACCES. Own the file by the container's
        # uid instead of loosening the mode: 0400 owned by appuser still means
        # nothing else on the host can read it, and root can regardless.
        uid = owner_uid
        if uid is None and containers:
            _, detected, _ = ssh.run(
                f"docker exec {containers[0]} id -u", stream=False
            )
            detected = (detected or "").strip()
            uid = int(detected) if detected.isdigit() else 0
            click.echo(f"→ container {containers[0]} runs as uid {uid}")

        ssh.run(f"install -d -m 0700 {directory}", stream=False)
        # Docker creates a missing bind-mount SOURCE as a DIRECTORY. A compose file that mounts the key
        # before any key was installed therefore leaves an empty directory at the key path, and
        # `cat > dir` then fails silently — the app sees a directory and every encrypted write 500s
        # ("Is a directory: /run/secrets/master.key"), as seen on a production droplet (2026-11-29).
        code, kind, _ = ssh.run(f"if [ -d {path} ]; then ls -A {path} | head -1 | grep -q . && echo full || echo empty; "
                                f"elif [ -e {path} ]; then echo file; else echo none; fi", stream=False)
        kind = (kind or "").strip()
        if kind == "full":
            raise click.ClickException(f"{path} is a non-empty DIRECTORY on the host — inspect it by hand; nothing was changed.")
        if kind == "empty":
            ssh.run(f"rmdir {path}", stream=False)
            click.echo(f"→ {path} was an empty directory (Docker creates a missing bind-mount source as one) — replaced")
            recreate_needed = True
        else:
            recreate_needed = False
        code, _, err = ssh.run(
            f"cat > {path} <<'OPS_MASTER_EOF'\n{key_spec}\nOPS_MASTER_EOF\n"
            f"chown {uid}:{uid} {path} && chmod 0400 {path} && test -f {path}",
            stream=False,
        )
        if code != 0:
            raise click.ClickException(f"Could not write {path}: {(err or '').strip()[:300]}")
        click.echo(f"→ wrote {path} (0400, owned by uid {uid})")
        if recreate_needed:
            click.echo(click.style(
                "! Running containers still mount the OLD directory. Recreate them (not just restart):\n"
                "      operationsdo stack restart --registry   (or: docker compose up -d --force-recreate)", fg="yellow"))

        # Prove it: the file must be readable INSIDE the containers, not merely
        # on the host. A missing mount is the failure this catches, and it is
        # indistinguishable from success until a backup cannot be decrypted.
        ok = True
        for container in containers:
            code, out, _ = ssh.run(
                f"docker exec {container} sh -c "
                f"'tr \",\" \"\\n\" < \"$OPS_MASTER_KEY_FILE\" 2>/dev/null "
                f"| cut -d: -f1 | tr \"\\n\" \" \"'",
                stream=False,
            )
            versions = (out or "").strip().replace(",", " ")
            if code == 0 and versions:
                click.echo(f"   {container}: reads the key (versions: {versions})")
            else:
                ok = False
                click.echo(click.style(
                    f"   {container}: CANNOT read the key — is the volume mounted "
                    "and OPS_MASTER_KEY_FILE set?", fg="red"))

    if ok:
        click.echo(click.style("✓ ", fg="green") + "master key installed and readable")
        # The keyring is cached per process. Writing the file and seeing it read
        # back from inside the container is NOT the same as the application
        # using it: until the process restarts, new values keep being written
        # under the OLD primary while every check here says success. Observed on
        # a live rotation — install reported v3, the API still reported v2.
        click.echo()
        click.echo(click.style(
            "! The running containers still hold the PREVIOUS keyring.", fg="yellow", bold=True))
        click.echo("  New values are still being encrypted under the old primary key")
        click.echo("  until they restart. Verify with `operationsdo crypto audit` that")
        click.echo("  primary_master_version is what you just installed:")
        click.echo(f"      docker compose restart {' '.join(containers)}")
    else:
        raise click.ClickException(
            "The key is on the host but not visible to the app. Add the mount:\n"
            f"  volumes:\n    - {path}:/run/secrets/master.key:ro\n"
            "  environment:\n    OPS_MASTER_KEY_FILE: /run/secrets/master.key"
        )


@crypto_group.command("status")
@click.option("--path", default=DEFAULT_KEY_PATH, show_default=True)
@click.option("--container", "containers", multiple=True,
              default=("operationsdo_backend", "operationsdo_worker"), show_default=True)
@click.pass_context
def status(ctx, path, containers):
    """Is a master key installed, mounted, and actually usable?

    Reports the key's *version* and never its value — enough to answer "which
    master is live" without putting the secret on a terminal.
    """
    from operations.cli import _open_ssh, _require_config

    config = _require_config(ctx)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        _, listing, _ = ssh.run(
            f"ls -l {path} 2>/dev/null || echo MISSING", stream=False
        )
        click.echo(f"host {path}: {(listing or '').strip()}")

        for container in containers:
            _, versions, _ = ssh.run(
                f"docker exec {container} sh -c "
                f"'tr \",\" \"\\n\" < \"$OPS_MASTER_KEY_FILE\" 2>/dev/null "
                f"| cut -d: -f1 | tr \"\\n\" \" \"'",
                stream=False,
            )
            versions = (versions or "").strip().replace(",", " ")
            click.echo(f"  {container}: {versions or 'no key visible'}")


@crypto_group.command("audit")
@click.option("--api-url", default=None,
              help="Backend to ask. Defaults to the rc's OPERATIONS_API_URL.")
@click.option("--verify", is_flag=True,
              help="Also decrypt a sample per key version. Catches a version "
                   "label reused with different key material, which no "
                   "structural check can see.")
@click.option("--token", default=None,
              help="Credential for the census. Needed because the rc's own "
                   "OPERATIONS_API_KEY is usually scoped to a single client and "
                   f"cannot read the fleet-wide audit. Defaults to the rc's "
                   f"{FLEET_KEY} when set.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def audit(ctx, api_url, verify, as_json, token):
    """Is it safe to rotate NEXTAUTH_SECRET? Can an old master be retired?

    Both questions are a census of key versions across every encrypted column,
    so both are answered here rather than guessed. Run it BEFORE changing a
    secret, not after.
    """
    import json as jsonlib

    import requests

    from operations.cli import _require_config
    from operations.commands import crypto_app
    from operations.commands.client_sync import _announce_target, _api_base, _headers

    config = _require_config(ctx)

    # A repo that declares CRYPTO_TARGETS carries its own audit script, so ask
    # THAT rather than an operations.do endpoint it does not have. operations.do
    # declares none and keeps the API path below, unchanged.
    if crypto_app.targets_from_config(config):
        crypto_app.audit(ctx, verify=verify, as_json=as_json)
        return

    base = _api_base(config, api_url)
    _announce_target(base)

    resp = _get_domain_first(
        base, "/do/crypto/audit" + ("?verify=1" if verify else ""),
        _headers(config, _fleet_token(config, token)), timeout=60)
    data = resp.json()["data"]

    if as_json:
        click.echo(jsonlib.dumps(data, indent=2))
        return

    ok = click.style("✓", fg="green")
    bad = click.style("✗", fg="red")

    click.echo(f"primary master: {data['primary_master_version'] or '(none)'}"
               f"   ring: {', '.join(data['master_versions_available']) or '(none)'}")
    if data.get("keyring_error"):
        click.echo(click.style(f"{bad} keyring: {data['keyring_error']}", fg="red"))

    click.echo()
    click.echo("encrypted columns")
    for column in data["columns"]:
        versions = ", ".join(f"{v}:{n}" for v, n in sorted(column["versions"].items()))
        click.echo(f"  {column['column']:42s} {column['total']:4d}  "
                   f"{versions or column['keyed_by']}")

    nextauth = data["nextauth_secret"]
    click.echo()
    click.echo(f"{ok if nextauth['safe_to_rotate'] else bad} NEXTAUTH_SECRET rotation")
    click.echo(f"  {nextauth['reason']}")
    for column, count in nextauth["legacy_by_column"].items():
        click.echo(click.style(f"    {column}: {count} still on legacy", fg="red"))

    master = data["master_key"]
    click.echo()
    click.echo(f"{ok if master['healthy'] else bad} master key")
    if master["unreadable_versions"]:
        click.echo(click.style(
            f"    NO KEY for {', '.join(master['unreadable_versions'])} — these "
            "values cannot be read. Put the retired key back on the ring.",
            fg="red", bold=True))
    if master["still_in_use"]:
        click.echo(f"    still in use (rotation unfinished): "
                   f"{', '.join(master['still_in_use'])}")
    if master["retirable_versions"]:
        click.echo(f"    safe to retire: {', '.join(master['retirable_versions'])}")

    chain = data["payload_chain"]
    click.echo()
    click.echo(f"{ok if chain['healthy'] else bad} client rc payloads: "
               f"{chain['readable']}/{chain['clients_with_rc']} readable")
    for slug in chain["orphaned_payloads"]:
        click.echo(click.style(f"    {slug}: rc stored with NO wrapped key", fg="red"))
    for row in chain["unreadable"]:
        click.echo(click.style(f"    {row['client']}: {row['error']}", fg="red"))

    if "verify" in data:
        verify_result = data["verify"]
        click.echo()
        click.echo(f"{ok if verify_result['ok'] else bad} sample decrypt "
                   f"({len(verify_result['samples'])} sampled)")
        for row in verify_result["failed"]:
            click.echo(click.style(
                f"    {row['column']} [{row['version']}]: {row['error']}", fg="red"))

    for warning in data.get("warnings", []):
        click.echo()
        click.echo(click.style(f"! {warning}", fg="yellow"))

    if not data.get("healthy", True):
        raise SystemExit(1)


@crypto_group.command("rotate")
@click.option("--apply", "apply_", is_flag=True,
              help="Actually re-encrypt. Without it this is a dry run.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def rotate(ctx, apply_, as_json, yes):
    """Move every encrypted value onto the primary key, for every app in the rc.

    Drives the standard ``scripts/crypto_keys.py`` inside each container named by
    the rc's ``CRYPTO_TARGETS`` — so the DSN and the key never leave the droplet.

    It audits before it writes and REFUSES to start if any value is encrypted
    under a version the keyring cannot read: rotating then would strand those
    rows on a key nobody has, and the operator needs to know that before a run
    reports it row by row.
    """
    from operations.commands import crypto_app

    crypto_app.rotate(ctx, apply=apply_, as_json=as_json, yes=yes)


@crypto_group.command("retire-key")
@click.argument("version")
@click.option("--backups-root", default="backups", show_default=True,
              help="Where `operationsdo do databases backup` writes its runs.")
@click.option("--ignore-backups", is_flag=True,
              help="Do not check retained backups. Only if you accept that any "
                   "dump still on this key becomes unrestorable.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def retire_key(ctx, version, backups_root, ignore_backups, yes):
    """Is it safe to drop VERSION from the keyring?

    Narrowing the ring is the only genuinely dangerous move in this system, and
    nothing refused it before: edit the rc, deploy, and a database is unreadable
    with no check anywhere in the path.

    Two things must be clear, and this answers both: no LIVE row is still on that
    key, and no RETAINED BACKUP still needs it to be restorable. The second is
    what bites on a weekly rotation -- the live database moves onto the new key
    in minutes, while last month's dump stays frozen on the key that was primary
    when it was taken.

    It reports and refuses; it does not edit the rc. The dangerous step is cheap
    to perform and impossible to undo, so a human does it having read the answer.
    """
    from operations.commands import crypto_app

    crypto_app.retire_key(ctx, version=version, backups_root=backups_root,
                          ignore_backups=ignore_backups, yes=yes)


@crypto_group.command("rotate-key")
@click.option("--key", "new_key", default=None,
              help="Use this key instead of generating one (e.g. it is already "
                   "in 1Password). Required when resuming past ESCROWED — the "
                   "journal never holds key material.")
@click.option("--new-version", default=None,
              help="Label for the new key. Defaults to the next unused vN.")
@click.option("--key-saved", is_flag=True,
              help="You have already stored the key offline. Skips the prompt; "
                   "needed for an unattended run.")
@click.option("--resume", is_flag=True, help="Continue an interrupted rotation.")
@click.option("--rollback", is_flag=True, help="Unwind an interrupted rotation.")
@click.option("--yes", is_flag=True, help="Skip confirmation prompts.")
@click.pass_context
def rotate_key(ctx, new_key, new_version, key_saved, resume, rollback, yes):
    """Rotate the keyring end to end: widen, deploy, re-encrypt, verify.

    Journalled on the droplet, so an interrupted run can be resumed from any
    machine or unwound. A failure at any step unwinds automatically, DATA FIRST:
    values come off the new key before the ring is allowed to narrow.

    It does NOT retire the old key. That step has no upside, is never urgent, and
    coupling it here would let an unattended run finish with an unreadable
    database. `operationsdo crypto retire-key` does it once the census and the retained
    backups both agree.

    If the unwind itself cannot finish it STOPS with both keys on the ring —
    which is the safe place to stand, not a failure to tidy away.
    """
    from operations.commands import crypto_rotate_key

    crypto_rotate_key.run(ctx, new_key=new_key, new_version=new_version, yes=yes,
                          resume=resume, rollback=rollback, key_saved=key_saved)
