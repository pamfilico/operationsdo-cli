"""`operationsdo stack rotate-env` — rotate ONE secret end-to-end: rc → GitLab CI file variable → deploy → verify.

WHY THIS EXISTS (2026-08-16 ads.example incident)
-------------------------------------------------
Two Next.js containers were exploited (React2Shell RCE) and their environment was read, so every
secret they held was burned: the SMTP2GO password, NEXTAUTH_SECRET, later the redis password and
the deploy SSH key. Rotating each one by hand meant, every time:

  1. edit `devops/operationsdo/suite.operationsdorc` (the single source of truth for prod env),
  2. re-upload the whole rc as the GitLab **File** CI/CD variable `SUITE_OPERATIONSDORC`
     (otherwise the *next* CI deploy silently puts the OLD secret back — this is the classic
     footgun: the rc on disk and the CI copy drift),
  3. verify the uploaded copy is byte-identical to the file,
  4. redeploy so the running containers actually get the new value (the CI deploy that had just
     run had shipped the old password because the var was updated after the job started),
  5. `operationsdo droplet verify` to prove the box is healthy with the new value.

That is five hand steps with two ordering traps. This command does all of them in the right
order and stops on the first failure. It works from any deployment project that has an rc.

WHAT IT DOES
------------
    operationsdo -c <rc> -t production rotate-env KEY VALUE            # set KEY=VALUE
    operationsdo -c <rc> -t production rotate-env KEY --generate 48    # random urlsafe secret of 48 chars
    operationsdo -c <rc> -t production rotate-env KEY VALUE --also EMAIL_SERVER_PASSWORD_CRAWLERAPP
                                                              # same value into extra keys
    ... --no-upload   (edit rc only)   --no-deploy (rc + CI var only)   --no-verify
    ... --dry-run     (show what would change, touch nothing)

  • rc: replaces `KEY=` wherever it already lives (any section, e.g. [DEFAULT] or [production]);
    if absent, inserts it into the [target] section. Backs the rc up to `<rc>.bak.<epoch>` first.
  • CI: upserts the rc as the File variable named after the file (`suite.operationsdorc` →
    `SUITE_OPERATIONSDORC`), protected, raw — then GETs it back and asserts identical content.
  • deploy: `operationsdo stack deploy --registry` semantics (pull :latest images, `up -d`) so containers pick up
    the new env; then `operationsdo droplet verify` (all checks incl. malware/nextjs).
  • never prints secret VALUES — only key names, lengths and a sha256 prefix.

WHEN TO USE IT
--------------
  Any credential that appeared in a compromised container, any leaked/expired token, scheduled
  rotation. If several keys share one value (SMTP user reused by two apps) pass `--also`.
"""

from __future__ import annotations

import hashlib
import re
import secrets
import time
from pathlib import Path

import click

from operations.commands import deploy as _deploy
from operations.commands import verify as _verify
from operations.commands.ci_vars import GITLAB_API, _api_request
from operations.gitlab_access import resolve
from operations.commands.upsert_var import _project_api_id, _upsert_file_var, _var_name
from operations.config import find_config, load_config, validate
from operations.ssh import SSHConnection, load_private_key


def _fp(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()[:10]


def replace_keys_in_rc(rc_path: Path, target: str, updates: dict[str, str]) -> dict[str, str]:
    """Replace `KEY=...` lines anywhere in the rc (first occurrence wins); insert missing keys right
    under `[target]`. Returns {key: "replaced"|"inserted"}. Preserves everything else verbatim."""
    lines = rc_path.read_text().splitlines()
    outcome = {}
    remaining = dict(updates)
    for i, ln in enumerate(lines):
        m = re.match(r"^(\s*)([A-Za-z0-9_]+)(\s*=)", ln)
        if m and m.group(2) in remaining:
            lines[i] = f"{m.group(2)}={remaining.pop(m.group(2))}"
            outcome[m.group(2)] = "replaced"
    if remaining:
        header = f"[{target}]"
        start = next((i for i, ln in enumerate(lines) if ln.strip() == header), None)
        if start is None:
            raise click.ClickException(f"Section [{target}] not found in {rc_path}")
        lines[start + 1 : start + 1] = [f"{k}={v}" for k, v in remaining.items()]
        for k in remaining:
            outcome[k] = "inserted"
    rc_path.write_text("\n".join(lines) + "\n")
    return outcome


def _fetch_file_var(token: str, project_id: str, key: str) -> str | None:
    status, body = _api_request("GET", f"{GITLAB_API}/projects/{project_id}/variables/{key}", token)
    return body.get("value") if status == 200 else None


def upload_rc_and_verify(rc_path: Path, config: dict, dry_run: bool = False) -> None:
    """Upsert the rc as its File CI variable and prove the remote copy equals the local file."""
    validate(config, ["GITLAB_REPO_URL"])
    token, project_id, key = resolve(config), _project_api_id(config["GITLAB_REPO_URL"]), _var_name(rc_path)
    content = rc_path.read_text()
    _upsert_file_var(token, project_id, key, content, protected=True, dry_run=dry_run)
    if dry_run:
        return
    remote = _fetch_file_var(token, project_id, key)
    if remote is None:
        raise click.ClickException(f"CI variable {key} not readable after upload")
    if remote.rstrip("\n") != content.rstrip("\n"):
        raise click.ClickException(f"CI variable {key} does NOT match the local rc after upload — stop and inspect")
    click.echo(f"  ✓ CI file variable {key} matches local rc ({len(content)} bytes)")


def run(ctx, key: str, value: str | None, generate: int, also: tuple[str, ...],
        upload: bool, do_deploy: bool, do_verify: bool) -> None:
    config = ctx.obj.get("config")
    if config is None:
        raise click.UsageError(f"Config file not found: {ctx.obj.get('_config_path', '.operationsdorc')}")
    target = ctx.obj.get("target", "production")
    rc_path = Path(find_config(ctx.obj.get("config_path"), target))
    dry = ctx.obj["dry_run"]

    if value is None and not generate:
        raise click.UsageError("Give VALUE, or --generate N for a random secret.")
    if value is None:
        value = secrets.token_urlsafe(generate)[:generate]
        click.echo(f"  generated {generate}-char secret for {key} (sha256 {_fp(value)}…)")
    keys = [key, *also]
    click.echo(f"rotate-env [{target}] {rc_path.name}: {', '.join(keys)}  (value len={len(value)}, sha256 {_fp(value)}…)")

    if dry:
        click.echo("  [dry-run] would: backup rc, replace keys, upload CI var, deploy, verify")
        return

    backup = rc_path.with_name(f"{rc_path.name}.bak.{int(time.time())}")
    backup.write_text(rc_path.read_text())
    outcome = replace_keys_in_rc(rc_path, target, {k: value for k in keys})
    for k, how in outcome.items():
        click.echo(f"  ✓ rc: {k} {how}")
    click.echo(f"  backup: {backup.name}")

    if not upload:
        click.echo("  --no-upload: CI variable NOT updated — the next CI deploy will ship the OLD value.")
        return
    upload_rc_and_verify(rc_path, config, dry_run=False)

    if not do_deploy:
        click.echo("  --no-deploy: containers still run the OLD value until the next deploy.")
        return
    fresh = load_config(rc_path, target)
    validate(fresh, _deploy.REQUIRED_KEYS)
    resolve(fresh)  # GitLab access: GITLAB_TOKEN, or operations.do — fail now, not mid-rotation
    with SSHConnection(host=fresh["DROPLET_IP"], user=fresh["DROPLET_USER"],
                       password=fresh.get("DROPLET_PASSWORD", ""), pkey=load_private_key(fresh),
                       verbose=ctx.obj["verbose"]) as ssh:
        # Like CI: --rollout (no teardown). A teardown first would stop an operations.do that this
        # very deploy then asks for a GitLab deploy token (2026-12-01 outage).
        _deploy.run(ssh, fresh, registry_mode=True, pull_images=True, rollout_mode=True, tag="latest")
    click.echo("  ✓ deployed with the new value")

    if do_verify:
        ctx.obj["config"] = fresh
        _verify.run(ctx, [])
