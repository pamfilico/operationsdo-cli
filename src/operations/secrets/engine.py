"""The rotation engine: preflight → (generate + stage | apply + pull) → publish → deploy → verify → record.

One run rotates one ``[rotation:…]`` section of one rc. Its progress is kept in two places that never
hold a value: the operations.do ledger (``/clients/<client>/rotations``, also the per-client lock) and
a local journal ``<rc>.rotation.json`` (mode 600). ``resume`` continues a run from its journal with the
value already staged in the rc (standard) or already stored in operations.do (platform) — a resumed
run never generates a second value.

    standard  [rotation:base64url32]   generate here → write the keys in [target] → push the stored rc
    smtp2go   [rotation:smtp2go]       operations.do generates it, sets it at SMTP2GO and writes it into
                                       the stored rc (point of no return) → pull that rc here

Then both publish the rc to its GitLab File variable (read back and compared), deploy like CI does
(``deploy --registry --rollout``: no teardown, so a self-hosted operations.do stays up), and verify:
every running container that carries a key holds the new fingerprint, plus the section's checks.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import click

from operations.config import load_config
from operations.secrets.sections import (
    GENERATORS,
    RotationError,
    Section,
    fingerprint,
    section_values,
    set_in_section,
)

_UUID = re.compile(r"[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")
ORDER = ("started", "applied", "staged", "published", "deployed", "verified")


@dataclass
class Journal:
    rotation_id: str
    section: str
    method: str
    keys: list[str]
    target: str
    reason: str
    status: str
    fp_old: str
    fp_new: str | None = None
    backup: str | None = None
    deployed_at: str | None = None
    extra: dict = field(default_factory=dict)


def journal_path(rc_path: Path) -> Path:
    return rc_path.with_name(rc_path.name + ".rotation.json")


def _save(rc_path: Path, j: Journal) -> None:
    path = journal_path(rc_path)
    path.write_text(json.dumps(asdict(j), indent=2), encoding="utf-8")
    os.chmod(path, 0o600)


def load_journal(rc_path: Path) -> Journal | None:
    path = journal_path(rc_path)
    return Journal(**json.loads(path.read_text(encoding="utf-8"))) if path.exists() else None


def _reached(j: Journal, status: str) -> bool:
    return ORDER.index(j.status) >= ORDER.index(status)


class Deps:
    """Everything outside this process, so the engine can be tested against fakes."""

    def __init__(self, config: dict, api, gitlab_upload, ssh_factory, deploy, http_get=None, smtp2go_api=None):
        self.config = config
        self.api = api                      # operations.do (ops_api.Api)
        self.gitlab_upload = gitlab_upload  # (rc_path, config) -> None, raises on mismatch
        self.ssh_factory = ssh_factory      # (config) -> context manager with .run(cmd, stream=False)
        self.deploy = deploy                # (ssh, config) -> None
        self.http_get = http_get            # (url) -> status code
        # SMTP2GO routes are account-wide: operations.do refuses an app's client-scoped key there.
        self.smtp2go_api = smtp2go_api or api
        self._client_id: str | None = None

    @property
    def client_id(self) -> str:
        ref = (self.config.get("OPERATIONS_CLIENT_ID") or self.config.get("OPERATIONS_CLIENT") or "").strip()
        if not ref:
            raise RotationError("The rc does not name its client (OPERATIONS_CLIENT_ID).")
        if _UUID.fullmatch(ref):
            return ref
        # An rc may name its client by slug; these routes take the id only (a slug answers 400).
        if self._client_id is None:
            row = next((c for c in self.api.get("/user/clients") or [] if c.get("slug") == ref), None)
            if row is None:
                raise RotationError(f"No client {ref!r} on operations.do (OPERATIONS_CLIENT_ID).")
            self._client_id = row["id"]
        return self._client_id


# ── steps ─────────────────────────────────────────────────────────────────────────────────────────

def _say(msg: str, ok: bool = True) -> None:
    click.echo(click.style("  ✓ " if ok else "  ✗ ", fg="green" if ok else "red") + msg)


def _stored_rc(deps: Deps) -> str:
    return (deps.api.post(f"/user/clients/{deps.client_id}/rc", {}) or {})["rc_text"]


def _ledger(deps: Deps, j: Journal, status: str, **fields) -> None:
    deps.api.call("PATCH", f"/clients/{deps.client_id}/rotations/{j.rotation_id}", body={"status": status, **fields})


def _smtp2go_target(deps: Deps, username: str) -> tuple[str, str | None]:
    """(stored SMTP2GO key id, sub-account id or None) of the account that holds ``username``."""
    for key in deps.smtp2go_api.get("/smtp2go/keys") or []:
        if key.get("nested_under") or not key.get("is_active", True):
            continue
        detail = deps.smtp2go_api.get(f"/smtp2go/keys/{key['id']}") or {}
        for account in detail.get("accounts") or []:
            if any(u.get("username") == username for u in account.get("smtp_users") or []):
                return key["id"], (account.get("external_id") if account.get("kind") == "subaccount" else None)
    raise RotationError(f"No SMTP2GO key held by operations.do reaches SMTP user {username!r}.")


def _user_keys(keys: list[str]) -> list[str]:
    """``X_PASSWORD`` → ``X_USER``: where each password's username lives. A suite rc suffixes the app
    (``EMAIL_SERVER_PASSWORD_MYAPP`` → ``EMAIL_SERVER_USER_MYAPP``)."""
    out = []
    for key in keys:
        m = re.fullmatch(r"(.+)_PASSWORD(_[A-Z0-9]+)?", key)
        if not m:
            raise RotationError(f"[rotation:smtp2go] keys must be *_PASSWORD or *_PASSWORD_<APP> keys (got {key})")
        out.append(f"{m.group(1)}_USER{m.group(2) or ''}")
    return out


def preflight(rc_path: Path, section: Section, target: str, deps: Deps) -> dict:
    """Changes nothing. → facts the later steps need."""
    text = rc_path.read_text(encoding="utf-8")
    values = section_values(text, target)
    current = {values[k] for k in section.keys}
    if len(current) != 1:
        raise RotationError(f"{', '.join(section.keys)} do not hold one value today in [{target}]; fix the rc first.")
    if _stored_rc(deps) != text:
        raise RotationError(f"{rc_path.name} differs from the rc operations.do stores for this client. "
                            "Push or pull it first (`operationsdo client status`).")
    _say(f"{rc_path.name} == the stored rc; {', '.join(section.keys)} hold one value (fp {fingerprint(current.pop())})")
    facts: dict = {}
    if section.method == "smtp2go":
        users = {values.get(k) for k in _user_keys(section.keys)}
        if len(users) != 1 or None in users or "" in users:
            raise RotationError(f"{', '.join(_user_keys(section.keys))} must all name one SMTP user.")
        username = users.pop()
        key_id, subaccount_id = _smtp2go_target(deps, username)
        facts.update(username=username, key_id=key_id, subaccount_id=subaccount_id)
        _say(f"SMTP user {username} found" + (f" (sub-account {subaccount_id})" if subaccount_id else ""))
    with deps.ssh_factory(deps.config) as ssh:
        code, _, _ = ssh.run("true", stream=False)
        if code != 0:
            raise RotationError("the droplet does not answer over SSH")
    _say(f"droplet {deps.config.get('DROPLET_IP')} reachable")
    return facts


def _stage_standard(rc_path: Path, section: Section, j: Journal) -> None:
    value = GENERATORS[section.generator]()
    text = rc_path.read_text(encoding="utf-8")
    new = set_in_section(text, j.target, {k: value for k in section.keys})
    rc_path.write_text(new, encoding="utf-8")
    os.chmod(rc_path, 0o600)
    j.fp_new = fingerprint(value)
    _say(f"staged a new {section.generator} value in [{j.target}] {', '.join(section.keys)} (fp {j.fp_new})")


def _apply_smtp2go(rc_path: Path, section: Section, j: Journal, deps: Deps, enable: bool) -> None:
    facts = j.extra
    data = deps.smtp2go_api.post(f"/smtp2go/keys/{facts['key_id']}/smtp-users/{facts['username']}/rotate-password", {
        "subaccount_id": facts.get("subaccount_id"), "client": deps.client_id,
        "password_keys": section.keys, "target": j.target, "enable": enable})
    j.fp_new = data["fingerprint"]
    _say(f"SMTP2GO: new password for {facts['username']} (fp {j.fp_new}), written into the stored rc — "
         "the old one no longer works")


def _pull(rc_path: Path, j: Journal, deps: Deps) -> None:
    text = _stored_rc(deps)
    values = section_values(text, j.target)
    got = {fingerprint(values[k]) for k in j.keys}
    if got != {j.fp_new}:
        raise RotationError(f"the stored rc does not hold the new value (fp {sorted(got)} ≠ {j.fp_new})")
    rc_path.write_text(text, encoding="utf-8")
    os.chmod(rc_path, 0o600)
    _say(f"pulled the stored rc into {rc_path.name} (mode 600)")


def _publish(rc_path: Path, j: Journal, deps: Deps) -> None:
    text = rc_path.read_text(encoding="utf-8")
    if j.method == "standard":
        deps.api.post(f"/user/clients/{deps.client_id}/sync", {"rc_text": text, "target": j.target})
        _say("pushed the rc to operations.do (stored copy)")
    deps.gitlab_upload(rc_path, deps.config)


def _deploy(rc_path: Path, j: Journal, deps: Deps) -> None:
    # The config was read before the value was staged: deploy from the rc AS IT IS NOW, or the env
    # file written to the droplet carries the old value (2026-12-01).
    deps.config = {**deps.config, **load_config(rc_path, j.target)}
    j.deployed_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    with deps.ssh_factory(deps.config) as ssh:
        deps.deploy(ssh, deps.config)
    _say("deployed (rollout: no teardown)")
    _recreate_holders(j, deps)


def _env_fps(ssh, name: str) -> dict[str, str]:
    """Every env var of container NAME → its value's 10-char sha256 fingerprint, hashed ON the droplet
    (no value crosses SSH)."""
    _, out, _ = ssh.run(
        f"docker exec {name} env 2>/dev/null | while IFS= read -r l; do "
        "printf '%s %s\\n' \"${l%%=*}\" \"$(printf %s \"${l#*=}\" | sha256sum | cut -c1-10)\"; done",
        stream=False)
    fps = {}
    for line in out.splitlines():
        var, _, digest = line.strip().partition(" ")
        if var and digest:
            fps[var] = digest
    return fps


def _holds(fps: dict[str, str], j: Journal, wanted: set[str]) -> list[str]:
    """The vars in one container that carry the rotated secret: named like a rotated key, or (a suite
    rc maps ``X_MYAPP`` to plain ``X`` in the container) holding a wanted fingerprint."""
    empty = fingerprint("")
    return [v for v, d in fps.items() if d != empty and (v in j.keys or d in wanted)]


def _containers(ssh, config: dict) -> list[tuple[str, bool]]:
    """Every running container → (name, is it THIS app's). On a shared host the neighbours carry keys of
    the same NAME (EMAIL_SERVER_PASSWORD) with their own values: matched by name alone, a rotation went on to
    recreate another tenant's services with this app's env file (2026-12-07; the command failed, by luck).
    This app's are the ones whose compose files live under DEPLOY_PATH (no DEPLOY_PATH: all of them)."""
    root = (config.get("DEPLOY_PATH") or "").rstrip("/")
    _, out, _ = ssh.run("docker ps --format '{{.Names}}|{{.Label \"com.docker.compose.project.working_dir\"}}'",
                        stream=False)
    found = []
    for line in out.splitlines():
        name, _, workdir = line.strip().partition("|")
        if name:
            found.append((name, not root or workdir == root or workdir.startswith(root + "/")))
    return found


def _deploy_env_file(config: dict) -> str | None:
    """The env file the deploy wrote and interpolates from: ``<DEPLOY_PATH>/<ENV_FILE>`` (absolute, since
    the recreate runs from the compose file's own folder)."""
    deploy_path = (config.get("DEPLOY_PATH") or "").rstrip("/")
    name = config.get("ENV_FILE") or ".env"
    if not deploy_path:
        return None
    return name if name.startswith("/") else f"{deploy_path}/{name}"


def _recreate_holders(j: Journal, deps: Deps) -> None:
    """Recreate every compose service OF THIS APP whose container carries a rotated key. A rollout recreates
    only what changed IMAGE; compose does not count a changed env file, so a rotated value would
    sit in the file while every container kept the old one (2026-12-01). Compose's own labels on
    each container say which project, files and service to recreate. Idempotent."""
    wanted = {f for f in (j.fp_old, j.fp_new) if f}
    with deps.ssh_factory(deps.config) as ssh:
        groups: dict[tuple[str, str, str], set[str]] = {}
        for name, ours in _containers(ssh, deps.config):
            if not ours or not _holds(_env_fps(ssh, name), j, wanted):
                continue
            _, labels, _ = ssh.run(
                "docker inspect -f '{{index .Config.Labels \"com.docker.compose.project\"}}|"
                "{{index .Config.Labels \"com.docker.compose.project.working_dir\"}}|"
                "{{index .Config.Labels \"com.docker.compose.project.config_files\"}}|"
                f"{{{{index .Config.Labels \"com.docker.compose.service\"}}}}' {name}", stream=False)
            parts = labels.strip().split("|")
            if len(parts) != 4 or not all(parts):
                raise RotationError(f"{name} carries {', '.join(j.keys)} but is not a compose service")
            project, workdir, files, service = parts
            groups.setdefault((project, workdir, files), set()).add(service)
        # The deploy's own env file, exactly as the rollout passes it (rollout.compose_up_wait): without
        # it, compose resolves every `${X_APP}` mapping in the recreated services from nothing, and a suite
        # container's NEXTAUTH_SECRET / DB URI / ... came up EMPTY (a suite's site answered 500 for 10 min, 2026-12-05).
        env_file = _deploy_env_file(deps.config)
        env_flag = f"--env-file {env_file} " if env_file else ""
        for (project, workdir, files), services in groups.items():
            flags = " ".join(f"-f {f}" for f in files.split(","))
            code, _, err = ssh.run(f"cd {workdir} && IMAGE_TAG=latest docker compose -p {project} {env_flag}{flags} "
                                   f"up -d --no-deps --force-recreate {' '.join(sorted(services))}", stream=False)
            if code != 0:
                raise RotationError(f"recreating {', '.join(sorted(services))} failed: {err.strip()[-200:]}")
            _say(f"recreated {', '.join(sorted(services))} so they read the new value")


def _verify(rc_path: Path, section: Section, j: Journal, deps: Deps, settle_s: int) -> None:
    """Every container var that carries the secret holds the NEW fingerprint, and none anywhere still
    holds the old one (a suite container sees plain ``X`` for the rc's ``X_<APP>``)."""
    carried = 0
    with deps.ssh_factory(deps.config) as ssh:
        holders = []
        plain_holders = []   # containers that carry it under the plain name an SMTP client reads
        for name, ours in _containers(ssh, deps.config):
            fps = _env_fps(ssh, name)
            if not ours:
                stale = [v for v, d in fps.items() if d == j.fp_old]
                if stale:
                    raise RotationError(f"{name} (another app on this host) {stale[0]} still holds the OLD value: "
                                        "rotate or redeploy it from its own rc")
                continue
            for var in _holds(fps, j, {f for f in (j.fp_old, j.fp_new) if f}):
                if fps[var] != j.fp_new:
                    raise RotationError(f"{name} {var} has fp {fps[var]}, expected {j.fp_new}"
                                        + (" (still the OLD value)" if fps[var] == j.fp_old else ""))
                carried += 1
                holders.append(name)
                if var in ("SMTP_PASSWORD", "EMAIL_SERVER_PASSWORD"):
                    plain_holders.append(name)
        if not carried:
            raise RotationError(f"no running container carries {', '.join(j.keys)}")
        _say(f"{carried} container value(s) hold fp {j.fp_new}: {', '.join(sorted(set(holders)))}")

        if section.method == "smtp2go":
            # Log in from a container that carries the PLAIN name with its host and user: a suite
            # passes every app's suffixed keys into every container, and one carrying only
            # EMAIL_SERVER_PASSWORD_<APP> has no EMAIL_SERVER_HOST (KeyError, 2026-12-03 and 2026-12-05).
            if not plain_holders:
                raise RotationError("no running container carries the password as SMTP_PASSWORD or "
                                    "EMAIL_SERVER_PASSWORD: nothing to test the login from")
            holder = sorted(set(plain_holders))[0]
            code, out, err = ssh.run(
                f"docker exec {holder} python -c \"import os,smtplib; s=smtplib.SMTP(os.environ.get('SMTP_HOST') or "
                f"os.environ['EMAIL_SERVER_HOST'], int(os.environ.get('SMTP_PORT') or os.environ['EMAIL_SERVER_PORT']), "
                f"timeout=20); s.starttls(); s.login(os.environ.get('SMTP_USER') or os.environ['EMAIL_SERVER_USER'], "
                f"os.environ.get('SMTP_PASSWORD') or os.environ['EMAIL_SERVER_PASSWORD']); s.quit(); print('login ok')\"",
                stream=False)
            if code != 0 or "login ok" not in out:
                raise RotationError(f"SMTP login with the new password failed in {holder}: {(err or out).strip()[-200:]}")
            _say(f"SMTP AUTH login with the new password works (from {holder})")

        nolog = [c[len("nolog:"):] for c in section.checks if c.startswith("nolog:")]
        if nolog:
            time.sleep(settle_s)
            for pattern in nolog:
                for name in sorted(set(holders)):
                    _, out, _ = ssh.run(f"docker logs --since {j.deployed_at} {name} 2>&1 | grep -c '{pattern}' || true",
                                        stream=False)
                    count = int((out.strip().splitlines() or ["0"])[-1] or 0)
                    if count:
                        raise RotationError(f"{name} logged {pattern!r} {count}× since the deploy")
            _say(f"no {', '.join(repr(p) for p in nolog)} in the logs since the deploy")

    for check in section.checks:
        if not check.startswith("http:"):
            continue
        spec = check[len("http:"):]
        url, _, want = spec.rpartition("=")
        if not url.startswith("http"):
            base = (deps.config.get("FRONTEND_URL") or deps.config.get("NEXTAUTH_URL") or "").rstrip("/")
            url = base + url
        got = deps.http_get(url)
        if str(got) != want:
            raise RotationError(f"{url} answered {got}, expected {want}")
        _say(f"{url} → {got}")


# ── the run ───────────────────────────────────────────────────────────────────────────────────────

def rotate(rc_path: Path, section: Section, target: str, deps: Deps, *, reason: str = "manual",
           enable: bool = False, settle_s: int = 60, force: bool = False) -> Journal:
    if load_journal(rc_path):
        raise RotationError(f"{journal_path(rc_path).name} exists: a rotation is in progress. "
                            "`operationsdo secrets resume` (or remove the journal if that run is truly dead).")
    old = section_values(rc_path.read_text(encoding="utf-8"), target)[section.keys[0]]
    click.echo(f"[{section.name}] {', '.join(section.keys)}  ({section.method})")
    facts = preflight(rc_path, section, target, deps)
    started = deps.api.post(f"/clients/{deps.client_id}/rotations", {
        "section": section.name, "method": section.method, "keys": section.keys, "reason": reason,
        "fp_old": fingerprint(old), "force": force})
    j = Journal(rotation_id=started["id"], section=section.name, method=section.method, keys=section.keys,
                target=target, reason=reason, status="started", fp_old=fingerprint(old), extra=facts)
    backup = rc_path.with_name(f"{rc_path.name}.bak.{int(time.time())}")
    shutil.copyfile(rc_path, backup)
    os.chmod(backup, 0o600)
    j.backup = str(backup)
    _save(rc_path, j)
    return _continue(rc_path, section, j, deps, enable=enable, settle_s=settle_s)


def resume(rc_path: Path, section: Section, deps: Deps, *, settle_s: int = 60) -> Journal:
    j = load_journal(rc_path)
    if j is None:
        raise RotationError("No rotation journal: nothing to resume.")
    click.echo(f"resuming [{j.section}] from '{j.status}' (rotation {j.rotation_id})")
    if j.method == "standard" and _reached(j, "staged"):
        values = section_values(rc_path.read_text(encoding="utf-8"), j.target)
        if {fingerprint(values[k]) for k in j.keys} != {j.fp_new}:
            raise RotationError("the rc no longer holds the staged value; restore it before resuming")
    return _continue(rc_path, section, j, deps, enable=False, settle_s=settle_s, resuming=True)


def _continue(rc_path: Path, section: Section, j: Journal, deps: Deps, *, enable: bool, settle_s: int,
              resuming: bool = False) -> Journal:
    try:
        if section.method == "standard":
            if not _reached(j, "staged"):
                _stage_standard(rc_path, section, j)
                j.status = "staged"; _save(rc_path, j); _ledger(deps, j, "staged", fp_new=j.fp_new)
        else:
            if not _reached(j, "applied"):
                _apply_smtp2go(rc_path, section, j, deps, enable)
                j.status = "applied"; _save(rc_path, j); _ledger(deps, j, "applied", fp_new=j.fp_new)
            if not _reached(j, "staged"):
                _pull(rc_path, j, deps)
                j.status = "staged"; _save(rc_path, j); _ledger(deps, j, "staged")
        if not _reached(j, "published"):
            _publish(rc_path, j, deps)
            j.status = "published"; _save(rc_path, j); _ledger(deps, j, "published")
        if not _reached(j, "deployed"):
            _deploy(rc_path, j, deps)
            j.status = "deployed"; _save(rc_path, j); _ledger(deps, j, "deployed")
        elif resuming:
            _deploy(rc_path, j, deps)       # a resumed run cannot know what the last deploy shipped; it is idempotent
            _save(rc_path, j)
        _verify(rc_path, section, j, deps, settle_s)
        j.status = "verified"
        _ledger(deps, j, "verified")
    except (RotationError, click.ClickException) as exc:
        message = exc.format_message() if isinstance(exc, click.ClickException) else str(exc)
        _say(message, ok=False)
        try:
            _ledger(deps, j, j.status, error=message[:500])
        except Exception:  # the ledger is a record; the journal is what resumes
            pass
        if j.status == "started" and j.method != "standard":
            # The platform call may have succeeded although we saw an error (a lost answer): then
            # the old password is already dead and the new one is only in the stored rc. Never roll
            # back on a guess — look.
            try:
                stored = section_values(_stored_rc(deps), j.target)
                local = section_values(rc_path.read_text(encoding="utf-8"), j.target)
                moved = {fingerprint(stored[k]) for k in j.keys if stored.get(k) != local.get(k)}
            except Exception:
                moved = {"unknown"}
            if moved:
                if moved != {"unknown"} and len(moved) == 1:
                    j.fp_new, j.status = moved.pop(), "applied"
                    _save(rc_path, j)
                raise RotationError(f"{message}\nthe stored rc changed (or could not be read): the provider may "
                                    "already have the new value. `operationsdo secrets resume`.") from None
        if j.status == "started" and j.backup and Path(j.backup).exists():
            shutil.copyfile(j.backup, rc_path)
            journal_path(rc_path).unlink(missing_ok=True)
            Path(j.backup).unlink(missing_ok=True)
            _ledger_safe(deps, j, "failed", message)
            raise RotationError(f"{message}\nnothing was changed (the rc is restored).") from None
        raise RotationError(f"{message}\nstopped after '{j.status}'. Fix the cause, then `operationsdo secrets "
                            "resume` (it continues with the same value).") from None
    journal_path(rc_path).unlink(missing_ok=True)
    if j.backup:
        Path(j.backup).unlink(missing_ok=True)   # it holds the old (now dead) value
    click.echo(click.style(f"✓ rotated {', '.join(j.keys)}: fp {j.fp_old} → {j.fp_new} (rotation {j.rotation_id})",
                           fg="green"))
    return j


def _ledger_safe(deps: Deps, j: Journal, status: str, message: str) -> None:
    try:
        _ledger(deps, j, status, error=message[:500])
    except Exception:
        pass
