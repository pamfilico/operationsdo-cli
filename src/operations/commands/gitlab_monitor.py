"""Watch CI without polling GitLab: what the runners run now, every job they ran, how long jobs
usually take, and what is left of a pipeline — all from operations.do, which reads the runner boxes
over SSH and records GitLab's webhooks. A job's lines come from the runner box (`--source
operationsdo`, the default) or GitLab's own trace (`--source gitlab`, one GitLab API call).

    operationsdo gitlab runner now [--watch]                 what runs now: job, phase, command, ETA
    operationsdo gitlab runner logs [--via ssh|api]          every job a runner ran (gitlab_runner.py)
    operationsdo gitlab runner jobs [--name N] [--all]       the recorded history, newest first
    operationsdo gitlab runner stats [--days 30]             per job: runs, failures, median, p90, trend
    operationsdo gitlab runner job JOB_ID [--source gitlab]  one job's lines
    operationsdo gitlab pipelines eta PIPELINE_ID            what is left of a pipeline
    operationsdo gitlab webhook install|status|remove        GitLab pushes job/pipeline events

Account-wide reads (now, jobs, stats, job, eta) use the rc's account key when it has one
(OPERATIONS_GITLAB_API_KEY), else its client key. Webhooks act on the rc's client.
"""

from __future__ import annotations

import functools
import json
import time

import click

from operations.ops_api import api_for, client_ref, seg

STATUS_COLOURS = {"running": "blue", "success": "green", "failed": "red", "canceled": "yellow",
                  "created": "yellow", "pending": "yellow"}
PHASES = {"preparing": "cloning", "script": "script", "finishing": "artifacts", "services": "services",
          "starting": "starting"}


def dur(seconds) -> str:
    if seconds is None:
        return "-"
    n = int(round(float(seconds)))
    return f"{n // 60}m{n % 60:02d}s" if n >= 60 else f"{n}s"


def _status(status: str | None) -> str:
    return click.style((status or "-").ljust(8), fg=STATUS_COLOURS.get(status or ""))


def _dump(data) -> None:
    click.echo(json.dumps(data, indent=2, default=str))


def account_api(fn):
    """--token / --api-url / --json, and an ``api`` that prefers the rc's account key."""

    @click.option("--token", default=None, help="operations.do API key (overrides the rc).")
    @click.option("--api-url", default=None, help="Override OPERATIONS_API_URL.")
    @click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
    @functools.wraps(fn)
    def wrapper(*args, token, api_url, as_json, **kwargs):
        config = (click.get_current_context().obj or {}).get("config") or {}
        try:
            api = api_for(config, token, api_url, account=True)
        except click.ClickException:
            api = api_for(config, token, api_url, account=False)
        return fn(*args, api=api, as_json=as_json, **kwargs)

    return wrapper


def _running_line(j: dict) -> str:
    phase = PHASES.get(j.get("phase") or "", j.get("phase") or "")
    if j.get("typical_s"):
        eta = (click.style(f"{dur(j.get('elapsed_s'))} — slower than usual (~{dur(j['typical_s'])})", fg="yellow")
               if j.get("slow") else
               f"{dur(j.get('elapsed_s'))} of ~{dur(j['typical_s'])}, ~{dur(j.get('eta_s'))} left")
    else:
        eta = f"{dur(j.get('elapsed_s'))} so far (no history yet)"
    out = f"  ▶ {j.get('name') or '#' + str(j['job_id'])}  [{phase}]  {eta}"
    out += f"\n      job {j['job_id']} · pipeline {j.get('pipeline_id') or '-'} · {j.get('project') or '-'}"
    if j.get("command"):
        out += f"\n      $ {j['command']}"
    return out


def _job_line(j: dict) -> str:
    took = dur(j.get("duration_s"))
    if j.get("typical_s"):
        took += f" / ~{dur(j['typical_s'])}"
    when = (j.get("started_at") or "")[:19].replace("T", " ")
    line = (f"{when:19s} {j['job_id']:<12} {_status(j.get('status'))} {(j.get('name') or '-')[:30]:30s} "
            f"{took:16s} {(j.get('project') or '-')}")
    if j.get("failure_reason") and j.get("status") == "failed":
        line += click.style(f"  ({j['failure_reason']})", fg="red")
    return line


# ── gitlab runner … ───────────────────────────────────────────────────────────

@click.command("now")
@click.option("--watch", "watch", type=int, default=0, metavar="SECONDS",
              help="Refresh every SECONDS (Ctrl-C to stop).")
@account_api
def runner_now(watch, api, as_json):
    """What every runner machine runs now: job, phase, current command, elapsed and ETA.

    Read from operations.do's cache (refreshed every 10 s while a job runs) — no SSH, no GitLab."""
    while True:
        data = api.sdk.gitlab.runner_machines.live()
        if as_json:
            _dump(data)
        else:
            if watch:
                click.clear()
                click.echo(time.strftime("%H:%M:%S"))
            for m in data.get("machines") or []:
                age = m.get("age_s")
                head = f"{m['machine']['name']}  ({m['machine'].get('ip_address') or '-'})"
                head += click.style(f"  read {age}s ago" if age is not None else "  never read", dim=True)
                click.echo(click.style(head, bold=True))
                running = m.get("running") or []
                for j in running:
                    click.echo(_running_line(j))
                if not running:
                    last = m.get("last") or {}
                    click.echo("  idle" + (f" — last: {last.get('name') or last.get('job_id')} "
                                           f"{last.get('status')} {dur(last.get('duration_s'))}" if last else ""))
        if not watch:
            return
        time.sleep(max(2, watch))


@click.command("jobs")
@click.option("--project", default=None, help="group/project path.")
@click.option("--name", default=None, help="Job name, e.g. build:backend.")
@click.option("--status", "status_filter", default=None)
@click.option("--machine", default=None, help="operations.do machine id.")
@click.option("--pipeline", type=int, default=None)
@click.option("--limit", default=25, show_default=True)
@click.option("--cursor", default=None, help="Continue from a previous page's next_cursor.")
@click.option("--all", "all_pages", is_flag=True, help="Follow every page.")
@account_api
def runner_jobs(project, name, status_filter, machine, pipeline, limit, cursor, all_pages, api, as_json):
    """The CI jobs operations.do recorded (from the runners and GitLab's webhooks), newest first."""
    params = {k: v for k, v in {"project": project, "name": name, "status": status_filter, "machine": machine,
                                "pipeline": pipeline, "limit": limit}.items() if v not in (None, "")}
    jobs, nxt = [], cursor
    while True:
        if nxt:
            params["cursor"] = nxt
        page = api.sdk.gitlab.runner_jobs.list(**params)
        jobs += page.get("jobs") or []
        nxt = page.get("next_cursor")
        if not (all_pages and nxt):
            break
    if as_json:
        return _dump({"jobs": jobs, "next_cursor": nxt})
    for j in jobs:
        click.echo(_job_line(j))
    if not jobs:
        click.echo("No jobs recorded.")
    if nxt and not all_pages:
        click.echo(click.style(f"more: --cursor {nxt}", dim=True))


@click.command("stats")
@click.option("--project", default=None, help="group/project path.")
@click.option("--days", default=30, show_default=True)
@account_api
def runner_stats(project, days, api, as_json):
    """Per job name: runs, failures, median and p90 duration, last run, trend (recent vs before)."""
    data = api.sdk.gitlab.runner_jobs.stats(**{k: v for k, v in {"project": project, "days": days}.items() if v})
    if as_json:
        return _dump(data)
    rows = data.get("jobs") or []
    if not rows:
        click.echo("No jobs recorded.")
        return
    click.echo(f"{'JOB':32s} {'RUNS':>5s} {'FAIL':>5s} {'MEDIAN':>8s} {'P90':>8s} {'LAST':>8s} {'TREND':>6s}  PROJECT")
    for s in rows:
        trend = "-" if not s.get("trend") else f"{'+' if s['trend'] > 1 else ''}{round((s['trend'] - 1) * 100)}%"
        click.echo(f"{(s['name'] or '-')[:32]:32s} {s['runs']:>5d} {s['failed']:>5d} {dur(s['median_s']):>8s} "
                   f"{dur(s['p90_s']):>8s} {dur(s['last_s']):>8s} "
                   f"{click.style(f'{trend:>6s}', fg='yellow' if (s.get('trend') or 0) > 1.2 else None)}  "
                   f"{s.get('project') or '-'}")


@click.command("job")
@click.argument("job_id", type=int)
@click.option("--source", type=click.Choice(["operationsdo", "gitlab"]), default="operationsdo", show_default=True,
              help="operationsdo: the runner box's lines for the job (no GitLab API); gitlab: GitLab's job trace.")
@click.option("--tail", default=200, show_default=True)
@account_api
def runner_job(job_id, source, tail, api, as_json):
    """One CI job: its record (typical duration included) and its lines from the runner box or GitLab."""
    data = api.sdk.gitlab.runner_jobs.get(job_id, source="gitlab" if source == "gitlab" else "runner",
                                          tail=tail)
    if as_json:
        return _dump(data)
    j = data.get("job")
    if j:
        click.echo(_job_line(j))
        if j.get("typical_s"):
            click.echo(click.style(f"usually ~{dur(j['typical_s'])} ({j.get('typical_runs')} run{'s' if j.get('typical_runs') != 1 else ''})", dim=True))
    if data.get("error"):
        click.echo(click.style(data["error"], fg="yellow"))
    if source == "gitlab" and data.get("trace"):
        click.echo(data["trace"]["trace"])
    for line in data.get("lines") or []:
        click.echo(line)


RUNNER_COMMANDS = (runner_now, runner_jobs, runner_stats, runner_job)


# ── gitlab pipelines eta ──────────────────────────────────────────────────────

@click.command("eta")
@click.argument("pipeline_id", type=int)
@click.option("--watch", "watch", type=int, default=0, metavar="SECONDS", help="Refresh every SECONDS until done.")
@account_api
def pipelines_eta(pipeline_id, watch, api, as_json):
    """What is left of a pipeline, from its jobs' typical durations (no GitLab API). Its waiting jobs
    are known once the GitLab webhook is installed; otherwise only the jobs a runner has taken."""
    while True:
        data = api.sdk.gitlab.runner_jobs.pipeline(pipeline_id)
        if as_json:
            _dump(data)
        else:
            if watch:
                click.clear()
            if not data.get("total"):
                click.echo(f"Nothing recorded for pipeline {pipeline_id} yet.")
            else:
                head = (f"pipeline {pipeline_id}: {data['done']}/{data['total']} jobs done"
                        + ("" if data.get("complete") else f" · ≈ {dur(data['remaining_s'])} left")
                        + (f" · {data['unknown_jobs']} job(s) with no history" if data.get("unknown_jobs") else ""))
                click.echo(click.style(head, bold=True))
                for j in data.get("jobs") or []:
                    extra = ""
                    if j.get("status") == "running" and j.get("eta_s") is not None:
                        extra = f"  ~{dur(j['eta_s'])} left"
                    elif j.get("status") in ("created", "pending") and j.get("typical_s"):
                        extra = f"  ~{dur(j['typical_s'])}"
                    click.echo(f"  {_status(j.get('status'))} {(j.get('stage') or '-')[:12]:12s} "
                               f"{(j.get('name') or '-')[:32]:32s} {dur(j.get('duration_s')):>8s}{extra}")
        if not watch or data.get("complete"):
            return
        time.sleep(max(2, watch))


# ── gitlab webhook … ──────────────────────────────────────────────────────────

def _client_api(ctx, token, api_url, explicit):
    config = (ctx.obj or {}).get("config") or {}
    api = api_for(config, token, api_url)
    api.client_id = client_ref(config, explicit)
    return api, f"/gitlab/clients/{seg(api.client_id)}/webhook"


def webhook_options(fn):
    @click.option("--client", "-C", "client", default=None, help="Client id or slug (default: rc OPERATIONS_CLIENT_ID).")
    @click.option("--token", default=None, help="operations.do API key (overrides the rc).")
    @click.option("--api-url", default=None, help="Override OPERATIONS_API_URL.")
    @click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
    @functools.wraps(fn)
    def wrapper(*args, client, token, api_url, as_json, **kwargs):
        api, path = _client_api(click.get_current_context(), token, api_url, client)
        return fn(*args, api=api, path=path, as_json=as_json, **kwargs)

    return wrapper


@click.group("webhook")
def webhook_group():
    """GitLab pushes every job and pipeline event to operations.do (job history, pipeline ETAs)
    instead of operations.do asking. Changes nothing about how GitLab runs jobs."""


def _webhook_line(w: dict) -> str:
    if not w.get("installed", True):
        return f"not installed on {w.get('project') or 'the project'}"
    last = (w.get("last_event_at") or "never")[:19].replace("T", " ")
    return (f"installed on {w.get('project')} · hook {w.get('hook_id')} · {w.get('events') or 0} event(s), "
            f"last {last}\n  {w.get('url')}")


@webhook_group.command("status")
@click.option("--check", is_flag=True, help="Also ask GitLab about the hook.")
@webhook_options
def webhook_status(check, api, path, as_json):
    data = api.sdk.gitlab.webhook.status(check=bool(check))
    if as_json:
        return _dump(data)
    click.echo(_webhook_line(data))
    if data.get("gitlab"):
        click.echo(f"  GitLab: {data['gitlab']}")


@webhook_group.command("install")
@webhook_options
def webhook_install(api, path, as_json):
    """Create (or re-point, rotating its secret) the job + pipeline webhook on the bound project."""
    data = api.sdk.gitlab.webhook.install()
    if as_json:
        return _dump(data)
    click.echo(_webhook_line({"installed": True, **data}))


@webhook_group.command("remove")
@click.option("--yes", is_flag=True, help="Do not ask.")
@webhook_options
def webhook_remove(yes, api, path, as_json):
    if not yes:
        click.confirm("Remove the GitLab webhook? Job history then comes only from the runners.", abort=True)
    data = api.sdk.gitlab.webhook.remove()
    if as_json:
        return _dump(data)
    click.echo(f"Removed from {data.get('project')}")


# ── gitlab pipelines history ──────────────────────────────────────────────────

@click.command("history")
@click.argument("pipeline_id", type=int, required=False)
@click.option("--project", default=None, help="group/project path: that project's pipelines, newest first.")
@click.option("--ref", default=None, help="Only this branch.")
@click.option("--status", "status_filter", default=None, help="success, failed, canceled …")
@click.option("--days", default=90, show_default=True)
@click.option("--limit", default=30, show_default=True)
@click.option("--backfill", "backfill_client", default=None, metavar="CLIENT",
              help="First load the client's last --limit pipelines from the GitLab API (~2 calls each).")
@account_api
def pipelines_history(pipeline_id, project, ref, status_filter, days, limit, backfill_client, api, as_json):
    """Recorded pipeline history (webhooks, runners, backfills) — no GitLab API to read it.

    \b
      history                       one line per project: runs, pass rate, typical duration, last result
      history --project P           that project's pipelines: result, jobs passed/failed/skipped, duration
      history ID                    one pipeline's stages and jobs, and where it failed
      history --backfill CLIENT     load older pipelines from GitLab first
    """
    if backfill_client:
        r = api.sdk.gitlab.pipeline_history.backfill(backfill_client, limit=limit)
        click.echo(f"backfill: {r.get('added')} added, {r.get('gitlab_calls')} GitLab calls"
                   + (click.style(f" — stopped: {r['stopped']}", fg="yellow") if r.get("stopped") else ""), err=True)
    if pipeline_id:
        d = api.sdk.gitlab.pipeline_history.get(pipeline_id)
        if as_json:
            return _dump(d)
        p = d.get("pipeline") or {}
        click.echo(click.style(f"#{pipeline_id} {p.get('status', '?')} {p.get('ref') or ''} {dur(p.get('duration_s'))}  "
                               f"{p.get('commit_title') or ''}", bold=True))
        if d.get("failed_job"):
            f = d["failed_job"]
            click.echo(click.style(f"failed at {f.get('stage')} › {f.get('name')} ({f.get('failure_reason') or '-'}) "
                                   f"— `gitlab runner job {f['job_id']}`", fg="red"))
        for st in d.get("stages") or []:
            click.echo(f"  {_status(st['status'])} {st['name']}  {dur(st.get('duration_s'))}")
            for j in st["jobs"]:
                allowed = " (allowed to fail)" if j.get("status") == "failed" and j.get("allow_failure") else ""
                click.echo(f"      {_status(j['status'])} {(j.get('name') or '-')[:36]:36s} {dur(j.get('duration_s')):>8s}"
                           f"  job {j['job_id']}{allowed}")
        return
    if not project:
        rows = api.sdk.gitlab.pipeline_history.projects(days)
        if as_json:
            return _dump(rows)
        click.echo(f"{'PROJECT':48s} {'RUNS':>5s} {'PASS':>5s} {'TYPICAL':>8s}  LAST")
        for r in rows:
            rate = "-" if r.get("pass_rate") is None else f"{round(r['pass_rate'] * 100)}%"
            last = r["last"]
            click.echo(f"{r['project'][:48]:48s} {r['pipelines']:>5d} {rate:>5s} {dur(r.get('median_s')):>8s}  "
                       f"{_status(last['status'])} #{last['pipeline_id']} {(last.get('started_at') or '')[:16].replace('T', ' ')}"
                       + (click.style(f"  {r['failing_streak']} failed in a row", fg="red") if r.get("failing_streak", 0) > 1 else ""))
        return
    params = {k: v for k, v in {"project": project, "ref": ref, "status": status_filter, "days": days,
                                "limit": limit}.items() if v not in (None, "")}
    data = api.sdk.gitlab.pipeline_history.list(**params)
    if as_json:
        return _dump(data)
    for p in data.get("pipelines") or []:
        j = p.get("jobs") or {}
        jobs = f"{j.get('success', 0)}✓ {j.get('failed', 0)}✗ {j.get('skipped', 0)} skipped" if j.get("total") else "-"
        click.echo(f"{(p.get('started_at') or p.get('queued_at') or '')[:16].replace('T', ' '):16s} #{p['pipeline_id']:<11} "
                   f"{_status(p['status'])} {(p.get('ref') or '-')[:16]:16s} {dur(p.get('duration_s')):>8s}  {jobs:24s} "
                   f"{(p.get('commit_title') or '')[:50]}")


@click.command("graph")
@click.option("--project", required=True, help="group/project path.")
@click.option("--pipeline", "pipeline_id", type=int, default=None, help="Default: the running pipeline, else the newest.")
@click.option("--refresh", is_flag=True, help="Re-read the repo's CI config from GitLab (one call).")
@click.option("--watch", "watch", type=int, default=0, metavar="SECONDS", help="Redraw every SECONDS while it runs.")
@account_api
def pipelines_graph(project, pipeline_id, refresh, watch, api, as_json):
    """The repo's CI graph (every job .gitlab-ci.yml defines, per stage, with needs) and one pipeline on it."""
    first = True
    while True:
        params = {"project": project}
        if pipeline_id:
            params["pipeline"] = pipeline_id
        if refresh and first:
            params["refresh"] = 1
        first = False
        g = api.sdk.gitlab.pipeline_history.graph(**params)
        if as_json:
            _dump(g)
        else:
            if watch:
                click.clear()
            p = g.get("pipeline") or {}
            click.echo(click.style(f"{g.get('project')}  #{p.get('pipeline_id', '-')} {p.get('status', '-')} {p.get('ref') or ''}"
                                   f"  ({g.get('source')} graph)", bold=True))
            for stage in g.get("stages") or []:
                click.echo(f"  {stage}")
                for n in (x for x in g.get("nodes") or [] if x["stage"] == stage):
                    needs = [e["from"] for e in g.get("edges") or [] if e["to"] == n["name"] and e["kind"] == "needs"]
                    extra = (f"  ~{dur(n.get('eta_s'))} left" if n["status"] == "running" and n.get("eta_s") is not None
                             else f"  {dur(n.get('duration_s'))}" if n.get("duration_s") else "")
                    click.echo(f"    {_status(n['status'])} {n['name'][:40]:40s}{extra}"
                               + (f"  needs: {', '.join(needs)}" if needs else ""))
        if not watch or (g.get("pipeline") or {}).get("status") not in ("created", "pending", "running", "preparing"):
            return
        time.sleep(max(2, watch))
