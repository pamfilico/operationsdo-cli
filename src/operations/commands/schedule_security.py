"""`operationsdo gitlab schedule-security` — create/update/delete the DAILY GitLab pipeline schedule that runs the
security tripwires (`operationsdo droplet verify` + `operationsdo droplet scan` against prod, dependency audit) without deploying.

WHY THIS EXISTS (2026-08-16 ads.example incident)
-------------------------------------------------
The miner ran for ~40 hours inside "healthy" containers because nothing looked. After the fix we
put `operationsdo droplet verify` + `operationsdo droplet scan` into the deploy job — but a box that isn't redeployed for two weeks
would go unchecked for two weeks. A scheduled pipeline closes that gap. It has to be created with
one variable, `SECURITY_SCAN=1`, that the repo's CI uses to (a) run the `security:*` jobs and
(b) make every build/deploy job `when: never` — otherwise the schedule would rebuild and redeploy
the whole suite every night just to run a scan (schedules count as a "forced rebuild" trigger in
our path-gated CI). Creating that by hand in the UI is a 6-click ritual that is easy to get subtly
wrong (missing variable → nightly full deploy). This command does it via the API, idempotently.

    operationsdo -c <rc> schedule-security                       # create or update (cron 17 5 * * * UTC, ref = GITLAB_BRANCH)
    operationsdo -c <rc> schedule-security --cron "0 3 * * *"    # different time
    operationsdo -c <rc> schedule-security --delete
    operationsdo -c <rc> schedule-security --list

The matching CI side lives in the deployment repo (`devops/.gitlab-ci/ci-security.yml` in
adsapp_monorepo): jobs `security:scan-prod` (installs this CLI, runs `operationsdo droplet verify` and
`operationsdo droplet scan` with the rc from the File CI variable) and `security:audit-deps` (pnpm/npm audit,
high+). Copy that file when onboarding another project.
"""

from __future__ import annotations

import urllib.parse

import click

from operations.commands.ci_vars import GITLAB_API, _api_request
from operations.gitlab_access import resolve
from operations.commands.upsert_var import _project_api_id
from operations.config import validate

DESCRIPTION = "Daily security sweep (operationsdo verify+scan vs prod, dependency audit) — no build/deploy"
VAR_KEY, VAR_VAL = "SECURITY_SCAN", "1"


def _find(token: str, pid: str) -> dict | None:
    st, body = _api_request("GET", f"{GITLAB_API}/projects/{pid}/pipeline_schedules?per_page=100", token)
    if st != 200:
        raise click.ClickException(f"list schedules failed: {st} {body}")
    return next((s for s in body if s.get("description") == DESCRIPTION), None)


def run(ctx, cron: str, delete: bool, list_only: bool) -> None:
    config = ctx.obj.get("config")
    if config is None:
        raise click.UsageError("Config file not found (use -c / -t).")
    validate(config, ["GITLAB_REPO_URL"])
    token, pid = resolve(config), _project_api_id(config["GITLAB_REPO_URL"])
    ref = config.get("GITLAB_BRANCH", "main")
    dry = ctx.obj["dry_run"]

    if list_only:
        st, body = _api_request("GET", f"{GITLAB_API}/projects/{pid}/pipeline_schedules?per_page=100", token)
        for s in body if st == 200 else []:
            click.echo(f"  #{s['id']} {s['description']!r} cron={s['cron']} ref={s['ref']} active={s['active']} next={s.get('next_run_at')}")
        if st == 200 and not body:
            click.echo("  (no schedules)")
        return

    existing = _find(token, pid)
    if delete:
        if not existing:
            click.echo("nothing to delete")
            return
        if dry:
            click.echo(f"[dry-run] would delete schedule #{existing['id']}")
            return
        st, _ = _api_request("DELETE", f"{GITLAB_API}/projects/{pid}/pipeline_schedules/{existing['id']}", token)
        click.echo(f"{'✓ deleted' if st in (200, 204) else '✗ delete failed'} schedule #{existing['id']}")
        return

    payload = {"description": DESCRIPTION, "ref": ref, "cron": cron, "cron_timezone": "UTC", "active": True}
    if dry:
        click.echo(f"[dry-run] would {'update #' + str(existing['id']) if existing else 'create'} schedule {payload} + var {VAR_KEY}={VAR_VAL}")
        return
    if existing:
        st, sched = _api_request("PUT", f"{GITLAB_API}/projects/{pid}/pipeline_schedules/{existing['id']}", token, payload)
    else:
        st, sched = _api_request("POST", f"{GITLAB_API}/projects/{pid}/pipeline_schedules", token, payload)
    if st not in (200, 201):
        raise click.ClickException(f"schedule upsert failed: {st} {sched}")
    sid = sched["id"]
    # ensure the variable
    st, detail = _api_request("GET", f"{GITLAB_API}/projects/{pid}/pipeline_schedules/{sid}", token)
    has = any(v["key"] == VAR_KEY for v in detail.get("variables", []))
    vurl = f"{GITLAB_API}/projects/{pid}/pipeline_schedules/{sid}/variables"
    st, _ = _api_request("PUT" if has else "POST", vurl + (f"/{VAR_KEY}" if has else ""), token,
                         {"key": VAR_KEY, "value": VAR_VAL})
    if st not in (200, 201):
        raise click.ClickException(f"schedule variable upsert failed: {st}")
    click.echo(f"✓ schedule #{sid} {'updated' if existing else 'created'}: cron={cron} UTC ref={ref} var {VAR_KEY}={VAR_VAL}")
    click.echo(f"  next run: {sched.get('next_run_at')}")
