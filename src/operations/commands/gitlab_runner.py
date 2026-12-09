"""`operationsdo gitlab runner` — the self-hosted GitLab runner on a droplet.

A sub-group of `operationsdo gitlab`: the runner is GitLab tooling that happens to live on a droplet, so
it sits beside `pipelines`, `mrs` and `vars` rather than at the top level. `operationsdo runner …` is kept
as a hidden alias for one release. The work itself is in ``operations.commands.runner``; this
module is only the click wiring.
"""

from __future__ import annotations

import json

import click

from operations.commands import runner
from operations import runner_logs
from operations.config import validate
from operations.context import _open_ssh, _require_config, _runner_cfg
from operations.ops_api import api_for, client_ref, seg


@click.group("runner")
@click.pass_context
def runner_group(ctx):
    """Run pipelines on the droplet instead of GitLab's metered shared runners.

    On a free namespace the shared-runner minutes run out and every job fails
    at once with `ci_quota_exceeded`. The droplet has no such quota.

        operationsdo -c <rc> -t production gitlab runner install
        operationsdo -c <rc> -t production gitlab runner register
        operationsdo -c <rc> -t production gitlab runner use local     # or: use cloud
        operationsdo -c <rc> -t production gitlab runner status

    Watching CI without polling GitLab:

        operationsdo gitlab runner now --watch 10     what runs now: job, phase, command, ETA
        operationsdo gitlab runner logs --via api     every job each machine ran
        operationsdo gitlab runner jobs / stats       the recorded history, typical durations
        operationsdo gitlab runner job ID [--source gitlab]

    Why did jobs wait? (from GitLab, via operations.do):

        operationsdo gitlab runner activity --since 2h    idle gaps while this project's jobs waited
        operationsdo gitlab runner jobs-of RUNNER_ID      every job one runner ran, all projects
        operationsdo gitlab pipelines timeline ID         who ran what, when, and how long it waited

    A runner machine that is full or misbehaving:

        operationsdo gitlab runner inspect MACHINE_ID     what fills its disk, what it runs
        operationsdo gitlab runner clean MACHINE_ID       free its disk
        operationsdo gitlab runner pause MACHINE_ID       no new jobs (resume: take them again)
    """
    pass


@runner_group.command("status")
@click.pass_context
def runner_status(ctx):
    """Show which side is picking up jobs, and why.

    With a droplet (DROPLET_IP set) it also checks the runner container there, exactly as before;
    without one (a project on a GROUP runner) it reports the GitLab side only.
    """
    config = _require_config(ctx)
    if not (config.get("DROPLET_IP") or "").strip():
        runner.status(None, config, _runner_cfg(ctx))
        return
    validate(config, runner.required_keys(_runner_cfg(ctx)))
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        runner.status(ssh, config, _runner_cfg(ctx))


@runner_group.command("install")
@click.pass_context
def runner_install(ctx):
    """Put the gitlab-runner container on the droplet (idempotent)."""
    config = _require_config(ctx)
    validate(config, runner.required_keys(_runner_cfg(ctx)))
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        runner.install(ssh, config, _runner_cfg(ctx))


@runner_group.command("register")
@click.pass_context
def runner_register(ctx):
    """Create the runner in GitLab and register the droplet against it."""
    config = _require_config(ctx)
    validate(config, runner.required_keys(_runner_cfg(ctx)))
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        runner.register(ssh, config, _runner_cfg(ctx), dry_run=ctx.obj["dry_run"])


@runner_group.command("use")
@click.argument("mode", type=click.Choice(["cloud", "local"]))
@click.pass_context
def runner_use(ctx, mode):
    """Route the pipeline to the droplet / group runner (local) or to GitLab (cloud).

    Only flips the project's shared-runner switch through operations.do — it never touches a
    droplet, so it needs no DROPLET_IP (a project on a GROUP runner has no droplet of its own).
    """
    config = _require_config(ctx)
    runner.use(config, mode, _runner_cfg(ctx), dry_run=ctx.obj["dry_run"])


@runner_group.command("remove")
@click.option("--keep-container", is_flag=True,
              help="Unregister from GitLab but leave the container in place.")
@click.pass_context
def runner_remove(ctx, keep_container):
    """Unregister the droplet runner and drop its container."""
    config = _require_config(ctx)
    validate(config, runner.required_keys(_runner_cfg(ctx)))
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        runner.remove(ssh, config, _runner_cfg(ctx), keep_container=keep_container)


@runner_group.command("configure")
@click.pass_context
def runner_configure(ctx):
    """Apply the rc's [runner] section to the registered runner, in place.

    Changes `concurrent`, the job `image`, and whether jobs build against the
    HOST Docker daemon (`docker_socket = true`) rather than a per-job dind
    service. Use this to change a LIVE runner: `register` can only set these at
    creation time, so the alternative is unregistering — which burns the
    runner's auth token and leaves the project with no runner in between.

    `docker_socket = true` is the one that matters for build time. dind gives
    every job an empty Docker daemon, so the layer cache and BuildKit cache are
    discarded between pipelines and an unchanged dependency tree is reinstalled
    from scratch every single run. Sharing the host daemon makes both persist.
    """
    config = _require_config(ctx)
    validate(config, runner.required_keys(_runner_cfg(ctx)))
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        runner.configure(ssh, config, _runner_cfg(ctx))


@runner_group.command("reclaim")
@click.option("--image-age", default="6h", show_default=True,
              help="Only remove images unreferenced for at least this long.")
@click.pass_context
def runner_reclaim(ctx, image_age):
    """Free the disk a runner leaves behind. SAFE on a live droplet.

    Removing a runner does not remove its build cache. With
    `docker_socket = true` that cache is persistent by design — it is what makes
    `--cache-from` hit between pipelines — and unbounded. adsapp's
    production droplet was left holding 39.4GB of build cache and 7.7GB of
    unreferenced images after its runner was deleted, on a disk that was 69%
    full and whose health checks had started timing out.

    This is NOT `operationsdo droplet cleanup`, which stops and removes every container and image
    — right before a redeploy, catastrophic on a box serving traffic. Nothing
    running is touched, and no VOLUME is touched at all: that is data, and 272MB
    of "reclaimable" volume is not worth one deleted database.

    Use --dry-run first if you want to see the numbers before anything goes.
    """
    config = _require_config(ctx)
    validate(config, runner.required_keys(_runner_cfg(ctx)))
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        runner.reclaim(ssh, config, _runner_cfg(ctx),
                       image_age=image_age, dry_run=ctx.obj["dry_run"])


@runner_group.command("cache")
@click.option("--prune", is_flag=True,
              help="Trim the build cache to [runner] build_cache_gb.")
@click.pass_context
def runner_cache(ctx, prune):
    """Show droplet disk / Docker usage; --prune trims the build cache.

    Only meaningful with `docker_socket = true`, where the build cache is
    persistent and therefore grows. A full disk makes `compose up` fail, which
    breaks a release AND its rollback — so this is worth running (or scheduling)
    on any droplet that builds its own images.
    """
    config = _require_config(ctx)
    validate(config, runner.required_keys(_runner_cfg(ctx)))
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        runner.cache(ssh, config, _runner_cfg(ctx), prune=prune)


@runner_group.command("setup")
@click.pass_context
def runner_setup(ctx):
    """install + register + configure + use local, in one go."""
    ctx.invoke(runner_install)
    ctx.invoke(runner_register)
    ctx.invoke(runner_use, mode="local")


# ── logs: what the runner itself recorded (no GitLab API, so no rate limit) ───────────────

_STATUS_MARK = {"success": "succeeded", "failed": "FAILED", "canceled": "canceled", "running": "running…"}


def _took(job: dict) -> str:
    d = job.get("duration_s")
    if d is None:
        return "…"
    d = int(d)
    return f"{d // 60}m{d % 60:02d}s" if d >= 60 else f"{d}s"


def _print_jobs(jobs: list[dict], runner_label: str | None = None) -> None:
    if not jobs:
        click.echo("  (no jobs in this window)")
        return
    click.echo(f"  {'STARTED':8} {'RUNNER':14} {'JOB':12} {'NAME':22} {'PIPELINE':11} {'STATUS':10} {'TOOK':7} PROJECT")
    for j in jobs:
        started = (j.get("started_at") or "")[11:19]
        status = _STATUS_MARK.get(j.get("status"), j.get("status"))
        click.echo(f"  {started:8} {(j.get('runner') or runner_label or '-')[:14]:14} {j['job_id']!s:12} "
                   f"{(j.get('name') or '-')[:22]:22} {(j.get('pipeline_id') or '-')!s:11} {status:10} "
                   f"{_took(j):7} {j.get('project') or '-'}"
                   + (f"  ({j['failure_reason']})" if j.get("status") == "failed" and j.get("failure_reason") else ""))


@runner_group.command("logs")
@click.option("--since", default=runner_logs.DEFAULT_SINCE, show_default=True,
              help="How far back: 30m, 2h, 1d.")
@click.option("--job", "job_id", type=int, default=None,
              help="Only this job: with SSH, every line the runner logged for it.")
@click.option("--via", type=click.Choice(["auto", "ssh", "api"]), default="auto", show_default=True,
              help="ssh = this rc's droplet (DROPLET_IP); api = every machine operations.do manages. "
                   "auto = ssh when the rc names a droplet, else api.")
@click.option("--api-url", default=None, help="operations.do to ask with --via api, e.g. http://localhost:7010.")
@click.option("--json", "as_json", is_flag=True, help="Print the parsed jobs as JSON.")
@click.pass_context
def runner_logs_cmd(ctx, since, job_id, via, api_url, as_json):
    """The jobs a runner took, read from the RUNNER'S OWN LOG on its droplet — not the GitLab API.

    Use it when GitLab answers 429 (rate limited) or to see which runner took which job:

        operationsdo -c devops/operationsdo/cirunner1.operationsdorc gitlab runner logs          # that box, over SSH
        operationsdo -c <any rc> gitlab runner logs --via api                                     # every machine operations.do manages
        operationsdo -c <rc> gitlab runner logs --since 3h
        operationsdo -c <rc> gitlab runner logs --job 18329466202                                 # everything logged for one job

    One line per job: when the runner received it, which runner, job and pipeline ids, project,
    status (running / succeeded / FAILED / canceled) and how long it took. A job's NAME
    (build:backend) and failure reason are logged when it ends, so a running job shows "-".
    Tokens are never printed.
    """
    try:
        since = runner_logs.valid_since(since)
    except ValueError as exc:
        raise click.UsageError(str(exc))
    config = _require_config(ctx)
    has_box = bool((config.get("DROPLET_IP") or "").strip())
    use_ssh = via == "ssh" or (via == "auto" and has_box)

    if use_ssh:
        if not has_box:
            raise click.UsageError("--via ssh needs an rc with DROPLET_IP (the runner's droplet).")
        with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
            code, out, err = ssh.run(runner_logs.log_command(since), stream=False)
        if code != 0:
            raise click.ClickException(f"reading the runner log failed: {(err or out).strip()[:300]}")
        jobs = runner_logs.parse(out)
        if job_id is not None:
            jobs = [j for j in jobs if j["job_id"] == job_id]
            if not as_json:
                for line in out.splitlines():
                    if f"job={job_id} " in line + " ":
                        click.echo(runner_logs.redact_line(line))
                return
        if as_json:
            click.echo(json.dumps(jobs, indent=2))
            return
        click.echo(f"{config.get('DROPLET_NAME') or config['DROPLET_IP']} — runner log, last {since}")
        _print_jobs(jobs)
        return

    api = api_for(config, api_url=api_url, quiet=False)
    data = api.sdk.gitlab.runner_machines.logs(since) or {}
    machines = data.get("machines") or []
    if job_id is not None:
        for m in machines:
            m["jobs"] = [j for j in m.get("jobs") or [] if j["job_id"] == job_id]
    if as_json:
        click.echo(json.dumps(machines, indent=2))
        return
    if not machines:
        click.echo("operations.do manages no runner machines. For a box set up from an rc, use that rc "
                   "(`--via ssh`).")
        return
    for m in machines:
        info = m.get("machine") or {}
        click.echo(f"{info.get('name')} ({info.get('ip_address') or '-'}) — runner log, last {since}")
        if m.get("error"):
            click.echo(f"  could not read it: {m['error']}")
            continue
        _print_jobs(m.get("jobs") or [], info.get("name"))


# ── machines: the droplets operations.do runs runners on ──────────────────────
#
# These talk only to operations.do (`/gitlab/clients/<client>/runner-machines…`); the
# droplet work — create, install, register, configure, resize — happens in its worker with
# the key it holds. The commands above (install/register/configure) remain the SSH-from-here
# path for a box this rc can already reach.

def _machines_api(ctx):
    config = _require_config(ctx)
    api = api_for(config, quiet=False)
    api.client_id = client_ref(config)
    return api, f"/gitlab/clients/{seg(api.client_id)}"


def _machine_line(m: dict) -> str:
    where = " · ".join(x for x in (m.get("size_slug"), m.get("region_slug"), m.get("ip_address")) if x)
    runner_id = m.get("gitlab_runner_id") or "-"
    return (f"{m['id']}  {m['name'][:24]:24s} {m['status']:12s} runner={runner_id!s:10s} {where}"
            + (f"\n    error: {m['last_error']}" if m.get("last_error") else ""))


@runner_group.command("machines")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
@click.pass_context
def runner_machines(ctx, as_json):
    """The runner machines of this client: id, status, GitLab runner id, size, address."""
    api, base = _machines_api(ctx)
    state = api.sdk.gitlab.runners.state()
    machines = [r["machine"] for r in state.get("runners") or [] if r.get("machine")]
    machines += state.get("machines") or []
    if as_json:
        click.echo(json.dumps(machines, indent=2))
        return
    if not machines:
        click.echo("No runner machines. `gitlab runner spawn NAME` makes one.")
        return
    for m in machines:
        click.echo(_machine_line(m))


@runner_group.command("spawn")
@click.argument("name")
@click.option("--size", default=None, help="Droplet size slug (default: operations.do's).")
@click.option("--region", default=None, help="Region slug (default: operations.do's).")
@click.option("--scope", type=click.Choice(["project", "group"]), default="project", show_default=True)
@click.option("--group", default=None, help="Ancestor group path, with --scope group.")
@click.option("--concurrent", type=int, default=1, show_default=True)
@click.option("--docker-socket/--no-docker-socket", default=True, show_default=True,
              help="Build on the host daemon (persistent cache).")
@click.option("--tag", "tags", multiple=True, help="Runner tag (repeatable); none = untagged.")
@click.pass_context
def runner_spawn(ctx, name, size, region, scope, group, concurrent, docker_socket, tags):
    """Spawn a new droplet that registers itself as a runner for this client's project.

    Returns at once with the machine (status `spawning`); `gitlab runner machines` shows it
    come up: spawning → installing → registering → ready, or error with the reason.
    """
    api, base = _machines_api(ctx)
    body = {"name": name, "scope": scope,
            "settings": {"concurrent": concurrent, "docker_socket": docker_socket, "tags": list(tags)}}
    if size:
        body["size"] = size
    if region:
        body["region"] = region
    if group:
        body["group"] = group
    m = api.sdk.gitlab.runner_machines.create(body) or {}
    click.echo(_machine_line(m))
    click.echo("Spawning. Watch it with `gitlab runner machines`.")


@runner_group.command("settings")
@click.argument("machine_id")
@click.argument("pairs", nargs=-1)
@click.option("--apply", is_flag=True, help="Also rewrite the box's config.toml now.")
@click.pass_context
def runner_settings(ctx, machine_id, pairs, apply):
    """Show, or set (KEY=VALUE …), a machine's [runner] settings held by operations.do.

    Keys: image, privileged, run_untagged, tags (comma separated), concurrent, docker_socket,
    build_cache_gb, url, runner_image. Setting stores; --apply (or `gitlab runner apply`)
    writes them to the machine.
    """
    api, base = _machines_api(ctx)
    if pairs:
        changes = {}
        for pair in pairs:
            if "=" not in pair:
                raise click.BadParameter(f"{pair!r} is not KEY=VALUE")
            key, value = pair.split("=", 1)
            changes[key.strip()] = value.strip()
        m = api.sdk.gitlab.runner_machines.update_settings(machine_id, changes) or {}
        if apply:
            m = api.sdk.gitlab.runner_machines.configure(machine_id) or {}
            click.echo(f"Applied: {m.get('summary') or 'configured'}")
    else:
        m = api.sdk.gitlab.runner_machines.get(machine_id)
    click.echo(json.dumps(m.get("settings") or {}, indent=2))


@runner_group.command("apply")
@click.argument("machine_id")
@click.pass_context
def runner_apply(ctx, machine_id):
    """Rewrite the machine's config.toml from its stored settings — operations.do does the SSH."""
    api, base = _machines_api(ctx)
    m = api.sdk.gitlab.runner_machines.configure(machine_id) or {}
    click.echo(f"Applied: {m.get('summary') or 'configured'}  ({m.get('status')})")


@runner_group.command("rename")
@click.argument("machine_id")
@click.argument("new_name")
@click.option("--droplet", is_flag=True, help="Also rename its DigitalOcean droplet.")
@click.pass_context
def runner_rename(ctx, machine_id, new_name, droplet):
    """Give a runner machine a new name (lowercase letters, digits and '-', at most 40).

    Its GitLab registrations keep their descriptions. Jobs are matched to the machine by a runner
    description equal to the name or starting with `<name>-`, so renaming a box to `ci3` claims every
    `ci3-*` registration on it. `apply` afterwards changes nothing: config.toml does not carry the name.
    """
    api, _ = _machines_api(ctx)
    m = api.sdk.gitlab.runner_machines.rename(machine_id, new_name, droplet=droplet) or {}
    click.echo(f"Renamed machine {machine_id}: {m.get('previous_name') or '?'} -> {m.get('name') or new_name}"
               + (" (droplet too)" if m.get("droplet_renamed") else ""))


@runner_group.command("resize")
@click.argument("machine_id")
@click.argument("size")
@click.pass_context
def runner_resize(ctx, machine_id, size):
    """Resize the machine's droplet up or down (power off → resize → power on, in the worker)."""
    api, base = _machines_api(ctx)
    m = api.sdk.gitlab.runner_machines.resize(machine_id, size) or {}
    click.echo(_machine_line(m))
    click.echo("Resizing. Watch it with `gitlab runner machines`.")


@runner_group.command("sizes")
@click.pass_context
def runner_sizes(ctx):
    """Droplet sizes and regions a runner machine can be spawned with or resized to."""
    api, _ = _machines_api(ctx)
    cat = api.sdk.gitlab.runners.catalogue()
    for s in cat.get("sizes") or []:
        gb = round((s.get("memory") or 0) / 1024)
        click.echo(f"{s['slug']:22s} {s.get('vcpus')!s:>2s} vCPU {gb:>3d} GB  ${s.get('price_monthly')}/mo")
    click.echo("regions: " + ", ".join(r["slug"] for r in cat.get("regions") or []))
    d = cat.get("defaults") or {}
    click.echo(f"defaults: {d.get('size')} in {d.get('region')}")


@runner_group.command("rm-machine")
@click.argument("machine_id")
@click.option("--droplet", is_flag=True, help="ALSO delete the droplet at DigitalOcean (irreversible).")
@click.option("--yes", is_flag=True, help="Do not ask.")
@click.pass_context
def runner_rm_machine(ctx, machine_id, droplet, yes):
    """Unregister the machine's runner and forget it; --droplet deletes the droplet too."""
    api, base = _machines_api(ctx)
    if droplet and not yes:
        click.confirm(f"Delete the droplet behind machine {machine_id} at DigitalOcean?", abort=True)
    out = api.sdk.gitlab.runner_machines.delete(machine_id, droplet=bool(droplet)) or {}
    click.echo(f"Removed machine {machine_id}" + (" and its droplet" if out.get("droplet_deleted") else ""))


# ── runners: the GitLab runner records themselves ─────────────────────────────
#
# A runner record can exist without a machine operations.do spawned: a hand-made box
# (cirunner1), a GitLab-hosted shared runner, or an orphan a failed spawn left behind.
# These manage the record; `rm-machine` is the one that also tears down a spawned box.

@runner_group.command("list")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
@click.pass_context
def runner_list(ctx, as_json):
    """Every GitLab runner this client's project can use: id, name, type, status, machine."""
    api, base = _machines_api(ctx)
    runners = api.sdk.gitlab.runners.state().get("runners") or []
    if as_json:
        click.echo(json.dumps(runners, indent=2))
        return
    if not runners:
        click.echo("No runners.")
        return
    for r in runners:
        m = r.get("machine") or {}
        click.echo(f"{r['id']!s:10s} {(r.get('description') or '-')[:28]:28s} {(r.get('runner_type') or '-'):14s} "
                   f"{(r.get('status') or '-'):16s} {'paused' if r.get('paused') else 'active':7s} "
                   f"machine={m.get('id') or '-'}")


def _set_paused(ctx, target: str, paused: bool) -> None:
    api, _ = _machines_api(ctx)
    word = "pause" if paused else "resume"
    if target.isdigit():
        getattr(api.sdk.gitlab.runners, word)(int(target))
        click.echo(f"{word.capitalize()}d runner {target}")
        return
    m = getattr(api.sdk.gitlab.runner_machines, word)(target) or {}
    ids = ", ".join(str(i) for i in m.get("runner_ids") or [])
    click.echo(f"{word.capitalize()}d machine {m.get('name') or target} (runners {ids})")


@runner_group.command("pause")
@click.argument("target", metavar="MACHINE_ID|RUNNER_ID")
@click.pass_context
def runner_pause(ctx, target):
    """Stop giving a runner NEW jobs (reversible with `resume`).

    The job it is running goes on, and the droplet stays up. Waiting jobs go to your other runners. A machine id (see
    `machines`) pauses the whole machine, in every group it serves; a number pauses that one registration.
    """
    _set_paused(ctx, target, True)


@runner_group.command("resume")
@click.argument("target", metavar="MACHINE_ID|RUNNER_ID")
@click.pass_context
def runner_resume(ctx, target):
    """Let a paused machine, or one runner registration, take jobs again."""
    _set_paused(ctx, target, False)


@runner_group.command("inspect")
@click.argument("machine_id")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
@click.pass_context
def runner_inspect(ctx, machine_id, as_json):
    """What fills a runner machine's disk, and what it is doing. Changes nothing."""
    api, _ = _machines_api(ctx)
    m = api.sdk.gitlab.runner_machines.inspect(machine_id) or {}
    if as_json:
        click.echo(json.dumps(m, indent=2))
        return
    guard = m.get("guard") or {}
    cleaning = "running" if m.get("cleaning") else "requested" if guard.get("clean_now") else "no"
    click.echo(_machine_line(m))
    click.echo(f"disk {m.get('disk_pct')}%   job running: {'yes' if m.get('job_running') else 'no'}   "
               f"cleaning: {cleaning}   last cleaned: {guard.get('pruned_at') or 'never'}")
    for r in m.get("registrations") or []:
        state = {True: "paused", False: "active"}.get(r.get("paused"), "unknown")
        click.echo(f"  {r['id']!s:10s} {(r.get('description') or '-')[:36]:36s} {state}")
    for name, text in (m.get("usage") or {}).items():
        if text:
            click.echo(f"\n{name}\n" + "\n".join(f"  {line}" for line in text.splitlines()))


@runner_group.command("clean")
@click.argument("machine_id")
@click.pass_context
def runner_clean(ctx, machine_id):
    """Free a runner machine's disk now.

    operations.do pauses the machine, lets its running job end, removes what nothing uses (images older than 6
    hours, stopped containers, unnamed volumes, build cache over its limit) and resumes it. Starts within a minute;
    follow it with `inspect`. A machine you paused yourself stays paused.
    """
    api, _ = _machines_api(ctx)
    m = api.sdk.gitlab.runner_machines.clean(machine_id) or {}
    click.echo(f"Cleaning {m.get('name') or machine_id} starts within a minute. "
               f"Follow it: operationsdo gitlab runner inspect {machine_id}")


@runner_group.command("rm")
@click.argument("runner_id", type=int)
@click.option("--yes", is_flag=True, help="Do not ask.")
@click.pass_context
def runner_rm(ctx, runner_id, yes):
    """Delete a GitLab runner record (an orphan, or a box you shut down yourself). For a machine
    operations.do spawned, use `rm-machine` — it also removes the droplet."""
    api, base = _machines_api(ctx)
    if not yes:
        click.confirm(f"Delete GitLab runner {runner_id}? It stops taking jobs at once.", abort=True)
    api.sdk.gitlab.runners.delete(runner_id)
    click.echo(f"Deleted runner {runner_id}")


@runner_group.command("attach")
@click.argument("machine_id")
@click.option("--group", default=None,
              help="GitLab group the box should also serve (default: this project's top group).")
@click.option("--scope", type=click.Choice(["group", "project"]), default="group", show_default=True)
@click.option("--name", default=None, help="Registration name (default: <machine>-<group>).")
@click.pass_context
def runner_attach(ctx, machine_id, group, scope, name):
    """Register an EXISTING runner machine for this rc's project or one of its groups.

    One box can serve several GitLab groups (pamfilico, group-b, operationsdo): run this with
    an rc of a client that lives in the group. operations.do holds the box's SSH key, creates the
    runner in GitLab and registers it on the box; the token never leaves operations.do.
    Idempotent: a box that already has that registration is left alone.

      operationsdo -c <an app rc in group-b> gitlab runner attach <machine id> --group group-b
    """
    api, base = _machines_api(ctx)
    out = api.sdk.gitlab.runners.attach(machine_id, scope=scope, group=group, name=name) or {}
    if out.get("attached"):
        click.echo(f"Registered {out.get('name')} on machine {machine_id} "
                   f"(GitLab runner {out.get('runner_id')}, {out.get('runner_type')})")
    else:
        click.echo(f"{out.get('name')} is already registered on machine {machine_id} — nothing to do")


# ── probes: which runner ran what, and when it sat idle while jobs waited ─────────────────────
#
# Read from GitLab's job lists by operations.do with the connector token; the rc's client key is
# enough, for the runners its project can use. Another project's job on a shared box shows only its
# path, name, stage, status and times.

def _span(job: dict) -> str:
    """``10:04:24-10:06:00``, ``10:04:24-…`` while it runs, ``not started`` before."""
    if not job.get("started_at"):
        return f"{'not started':17}"
    return f"{_hms(job.get('started_at'))}-{_hms(job.get('finished_at')) if job.get('finished_at') else '…':8}"


def _hms(stamp: str | None) -> str:
    return (stamp or "")[11:19] or "--:--:--"


def _secs(value) -> str:
    if value is None:
        return "-"
    n = int(round(float(value)))
    return f"{n // 60}m{n % 60:02d}s" if n >= 60 else f"{n}s"


def _probe_job_line(j: dict) -> str:
    runner = (j.get("runner") or {}).get("description") or "-"
    return (f"  {_span(j)}  {_secs(j.get('queued_duration')):7} "
            f"{j.get('id')!s:11} {(j.get('name') or '-')[:24]:24} {(j.get('stage') or '-')[:10]:10} "
            f"{(j.get('status') or '-'):9} {runner[:20]:20} {j.get('project') or '-'}")


_PROBE_HEADER = (f"  {'START':8}-{'END':8}  {'WAITED':7} {'JOB':11} {'NAME':24} {'STAGE':10} "
                 f"{'STATUS':9} {'RUNNER':20} PROJECT")


@runner_group.command("jobs-of")
@click.argument("runner_id", type=int)
@click.option("--since", default="2h", show_default=True, help="30m / 2h / 1d or an ISO time.")
@click.option("--until", default=None, help="End of the window (default: now).")
@click.option("--status", "status_filter", default=None, help="running / pending / success / failed / canceled.")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
@click.pass_context
def runner_jobs_of(ctx, runner_id, since, until, status_filter, as_json):
    """Every job one runner ran in a window, across every project it serves (from GitLab, via operations.do).

    The runner id is from `gitlab runner list`. WAITED is how long each job sat pending before a runner took it.

      operationsdo -c <rc> gitlab runner jobs-of 12345 --since 2h
    """
    api, _ = _machines_api(ctx)
    jobs = api.sdk.gitlab.runners.jobs(runner_id, since=since, until=until, status=status_filter) or []
    if as_json:
        click.echo(json.dumps(jobs, indent=2))
        return
    if not jobs:
        click.echo(f"Runner {runner_id} ran no jobs in this window.")
        return
    click.echo(_PROBE_HEADER)
    for j in sorted(jobs, key=lambda j: j.get("started_at") or "~"):
        click.echo(_probe_job_line(j))


@runner_group.command("activity")
@click.option("--since", default=None, help="30m / 2h / 1d or an ISO time (default 2h, or the pipeline's start).")
@click.option("--until", default=None, help="End of the window (default: now, or the pipeline's end).")
@click.option("--pipeline", "pipeline_id", type=int, default=None,
              help="Only this pipeline's jobs count as waiting; without --since the window is its life.")
@click.option("--json", "as_json", is_flag=True, help="Print the raw JSON.")
@click.pass_context
def runner_activity(ctx, since, until, pipeline_id, as_json):
    """Each runner's jobs and the gaps where it ran nothing — flagged when this project's jobs waited meanwhile.

    A gap "idle while N jobs waited" is time a runner could have worked and did not: a feeder polling
    other registrations, a paused runner, tags that do not match.

      operationsdo -c <rc> gitlab runner activity --since 2h
      operationsdo -c <rc> gitlab runner activity --pipeline 123456
    """
    api, _ = _machines_api(ctx)
    data = api.sdk.gitlab.runners.activity(since=since, until=until, pipeline=pipeline_id) or {}
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    w = data.get("window") or {}
    click.echo(f"Window {w.get('since')} → {w.get('until')}"
               + (f"  (pipeline {data['pipeline']})" if data.get("pipeline") else "")
               + f"  · {data.get('project_jobs', 0)} project jobs")
    for row in data.get("runners") or []:
        r = row.get("runner") or {}
        state = "paused" if r.get("paused") else ("online" if r.get("online") else "offline")
        click.echo(f"\nrunner {r.get('id')}  {r.get('description') or '-'}  ({r.get('type') or '-'}, {state})")
        if row.get("skipped"):
            click.echo(f"  skipped: {row['skipped']}")
            continue
        events = [(j.get("started_at") or "~", _probe_job_line(j)) for j in row.get("jobs") or []]
        for g in row.get("idle_gaps") or []:
            waited = g.get("waiting") or []
            line = f"  {_hms(g.get('from'))}-{_hms(g.get('to'))}  idle {_secs(g.get('seconds'))}"
            if waited:
                names = ", ".join(f"{x.get('name')} #{x.get('id')}" for x in waited[:4])
                more = f" +{len(waited) - 4}" if len(waited) > 4 else ""
                line = click.style(f"{line} — idle while {len(waited)} job{'s' if len(waited) != 1 else ''} "
                                   f"waited ({_secs(g.get('waiting_seconds'))}): {names}{more}", fg="yellow")
            events.append((g.get("from") or "", line))
        if not events:
            click.echo("  (no jobs and no gaps in this window)")
        for _, line in sorted(events, key=lambda e: e[0]):
            click.echo(line)
        if row.get("truncated"):
            click.echo("  … more jobs than one walk reads (1,000): narrow the window")
    summary = data.get("summary") or {}
    if summary.get("runners"):
        click.echo("\nIdle while jobs waited:")
        for s in summary["runners"]:
            click.echo(f"  {s.get('description') or s.get('id')!s:28} {_secs(s.get('idle_while_waiting_seconds')):>8} "
                       f"in {s.get('gaps_with_waiting', 0)} gap(s)   (idle {_secs(s.get('idle_seconds'))}, "
                       f"{s.get('jobs', 0)} jobs)")
        click.echo(f"  {'total':28} {_secs(summary.get('idle_while_waiting_seconds')):>8}")


# now / logs / jobs / stats / job — watching CI without polling GitLab (gitlab_monitor.py)
from operations.commands.gitlab_monitor import RUNNER_COMMANDS  # noqa: E402

for _cmd in RUNNER_COMMANDS:
    runner_group.add_command(_cmd)


@click.group("runner", hidden=True)
@click.pass_context
def runner_alias(ctx):
    """Deprecated spelling of `operationsdo gitlab runner`."""
    click.echo("`operationsdo runner` is now `operationsdo gitlab runner`; the old spelling goes away in a later "
               "release.", err=True)


for _name, _cmd in runner_group.commands.items():
    runner_alias.add_command(_cmd, _name)
