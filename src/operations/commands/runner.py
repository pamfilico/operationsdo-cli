"""Self-hosted GitLab runner on the droplet, and switching between it and GitLab's.

Why this exists
---------------
GitLab's shared runners are metered. On a free namespace the minutes run out
mid-month and *every* job in the pipeline fails at once with
``ci_quota_exceeded`` — lint, test, build and deploy alike. Nothing is wrong
with the code, but nothing can ship either, and the failure looks like a broken
pipeline rather than a billing wall.

A runner on the droplet you already pay for has no minute quota. The droplet is
also already the deploy target, already logged into the container registry and
already has Docker, so it needs no new infrastructure.

Switching is the point
----------------------
This is deliberately reversible. ``use cloud`` and ``use local`` flip **one**
project setting — ``shared_runners_enabled`` — and pause or resume the droplet
runner to match, so exactly one side picks jobs up:

    operationsdo -c <rc> -t production runner use local    # droplet runs the pipeline
    operationsdo -c <rc> -t production runner use cloud    # GitLab's runners do

No ``.gitlab-ci.yml`` edit, no job tags. The droplet runner registers as
*untagged* so it accepts the same jobs the shared runners were accepting; tag it
via ``[runner] tags`` only if you want the opposite.

Executor
--------
``docker`` with ``privileged = true``. The pipelines here run ``image:
docker:latest`` with a ``docker:dind`` service, and dind cannot start
unprivileged. The runner itself is a container with the host Docker socket
mounted, so removing it leaves nothing behind but the images it pulled.

GitLab is never called from here
--------------------------------
Every runner call goes to operations.do (``/gitlab/clients/<client>/runners…``) with
the rc's own operations.do key; operations.do creates the runner with the connector
token it holds (the modern ``POST /user/runners`` flow, ``create_runner`` scope) and
hands the runner's authentication token back once, which is what the droplet is
registered with over SSH. So the rc carries no GitLab token and names no repo — the
project is the client's binding.
"""

from __future__ import annotations

import json
import click

from operations.ops_api import api_for, client_ref, seg

#: Only the droplet. The CLI never talks to GitLab here: every runner call goes to
#: operations.do (`/gitlab/clients/<client>/runners…`) with the rc's own operations.do key,
#: and operations.do uses the connector token it holds. So no GITLAB_TOKEN and no
#: GITLAB_REPO_URL — the project is the client's binding. `_ops()` checks the two
#: OPERATIONS_* keys and says which one is missing.
REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER"]


def required_keys(runner_cfg: dict | None = None) -> list[str]:
    """Keys this rc must carry: the droplet, whatever the scope.

    GitLab is reached through operations.do, so neither scope needs GITLAB_REPO_URL — a
    project runner registers against the client's bound project, a group runner against
    an ancestor group of it (`[runner] group`).
    """
    return list(REQUIRED_KEYS)

#: Defaults for every key of the rc's ``[runner]`` section. A missing section is
#: not an error — these values alone are enough to stand a runner up.
DEFAULTS: dict[str, str] = {
    "url": "https://gitlab.com",
    # project | group.
    #
    # `project` locks the runner to one repo, which is right when the runner
    # lives on that app's own droplet: a box paid for by one app must not
    # quietly run another app's pipelines while serving its production.
    #
    # `group` serves every project in a GitLab group from one runner. The
    # objection above was never about sharing — it was about sharing a machine
    # WITH PRODUCTION. On a droplet dedicated to CI there is no production to
    # starve and no deploy that can delete the runner, so one group runner
    # replaces N per-repo registrations and the repos need no setup at all.
    "scope": "project",
    # Group full path or numeric id, e.g. "pamfilico". Required when
    # scope = group; ignored otherwise.
    "group": "",
    "name": "",            # blank -> derived from the project path
    "executor": "docker",
    "image": "docker:latest",
    "privileged": "true",
    "run_untagged": "true",
    "tags": "",            # blank -> untagged, so it takes the same jobs as shared runners
    "concurrent": "2",
    "container": "gitlab-runner",
    "config_dir": "/etc/gitlab-runner",
    "runner_image": "gitlab/gitlab-runner:latest",
    # Build job containers against the HOST Docker daemon instead of a
    # per-job dind service. dind hands every job a brand-new, empty daemon, so
    # the layer cache and the BuildKit cache are thrown away between runs and
    # `--cache-from` can never hit — which is why an unchanged dependency tree
    # still gets reinstalled from scratch on every pipeline. Sharing the host
    # daemon makes both caches persist across jobs. The trade is that CI job
    # containers can then drive the daemon that also runs production, which is
    # the same authority the runner container itself already holds (it mounts
    # the socket to spawn jobs at all), so it grants CI nothing new on this box.
    "docker_socket": "false",
    # Ceiling for the persistent BuildKit cache, in GB. A cache that grows
    # unbounded eventually fills the disk, and a full disk makes `compose up`
    # fail — breaking the release AND its rollback.
    "build_cache_gb": "6",
}


def settings(runner_cfg: dict[str, str] | None) -> dict[str, str]:
    """Merge the rc's ``[runner]`` section over the defaults."""
    merged = dict(DEFAULTS)
    for key, value in (runner_cfg or {}).items():
        if value is not None and str(value).strip() != "":
            merged[key.lower()] = str(value).strip()
    return merged


def _truthy(value: str) -> bool:
    return str(value).strip().lower() in ("1", "true", "yes", "on")


def _ops(config: dict):
    """operations.do and the runners path of this rc's client."""
    api = api_for(config, quiet=True)
    api.client_id = client_ref(config)
    return api, f"/gitlab/clients/{seg(api.client_id)}/runners"


def _kind(opts: dict) -> str:
    return "group_type" if opts["scope"].strip().lower() == "group" else "project_type"


def _own_runners(state: dict, opts: dict) -> list[dict]:
    """Runners this registration can own — never GitLab's shared fleet.

    The listing holds every runner the project can USE, which on gitlab.com includes
    dozens of GitLab-owned shared runners; only the project's own (or, for scope = group,
    the group's) may ever be paused, deleted or matched by name.
    """
    kind = _kind(opts)
    return [r for r in (state.get("runners") or []) if r.get("runner_type") == kind]


def _description(opts: dict, state: dict) -> str:
    if opts["name"]:
        return opts["name"]
    if _kind(opts) == "group_type":
        return f"{opts['group'].strip().rsplit('/', 1)[-1]}-group-runner"
    project_path = (state.get("binding") or {}).get("project_path") or "project"
    return f"{project_path.rsplit('/', 1)[-1]}-droplet"


def _container_running(ssh, name: str) -> bool:
    code, out, _ = ssh.run(
        f"docker inspect -f '{{{{.State.Running}}}}' {name} 2>/dev/null", stream=False
    )
    return code == 0 and "true" in (out or "").lower()


# --------------------------------------------------------------------------- #
# status
# --------------------------------------------------------------------------- #
def status(ssh, config: dict, runner_cfg: dict | None = None) -> None:
    """Report which side is currently picking up jobs, and why."""
    opts = settings(runner_cfg)
    api, path = _ops(config)
    state = api.sdk.gitlab.runners.state()
    binding = state.get("binding") or {}
    shared_on = bool(state.get("shared_runners_enabled"))
    runners = _own_runners(state, opts)

    click.echo(f"Project: {binding.get('project_path')} (id {binding.get('project_id')})"
               f"  — client {(binding.get('client') or {}).get('slug')} via operations.do")
    click.echo(f"Shared (cloud) runners enabled: {shared_on}")

    if ssh is not None:
        running = _container_running(ssh, opts["container"])
        click.echo(f"Droplet runner container '{opts['container']}': "
                   f"{'running' if running else 'not running'}")

    label = "Group" if _kind(opts) == "group_type" else "Project-level"
    if not runners:
        click.echo(f"{label} runners: none registered")
    else:
        click.echo(f"{label} runners:")
        for r in runners:
            state_word = "paused" if r.get("paused") else "active"
            click.echo(
                f"  - id={r.get('id')} {r.get('description') or '(no description)'} "
                f"[{state_word}] online={r.get('online')} tags={r.get('tag_list') or '[]'}"
            )

    local_active = any(not r.get("paused") for r in runners)
    if shared_on and not local_active:
        click.echo("\nMode: CLOUD — GitLab's shared runners (metered).")
    elif local_active and not shared_on:
        click.echo("\nMode: LOCAL — the droplet runner (no minutes consumed).")
    elif local_active and shared_on:
        click.echo("\nMode: BOTH — either side may pick a job up. "
                   "Run `gitlab runner use local` or `gitlab runner use cloud` to make it definite.")
    else:
        click.echo("\nMode: NONE — no runner can take a job. The pipeline will hang.")


# --------------------------------------------------------------------------- #
# install
# --------------------------------------------------------------------------- #
def install(ssh, config: dict, runner_cfg: dict | None = None) -> None:
    """Put the gitlab-runner container on the droplet (idempotent)."""
    opts = settings(runner_cfg)
    name = opts["container"]

    code, _, _ = ssh.run("command -v docker", stream=False)
    if code != 0:
        raise click.ClickException("Docker is not installed on the droplet — run `operationsdo droplet setup` first")

    if _container_running(ssh, name):
        click.echo(f"Runner container '{name}' already running")
    else:
        click.echo(f"Starting runner container '{name}'...")
        # The host Docker socket (not dind) so job containers are siblings: the
        # runner stays a thin supervisor and removing it leaves no state behind.
        cmd = (
            f"docker rm -f {name} >/dev/null 2>&1; "
            f"docker run -d --name {name} --restart always "
            f"-v {opts['config_dir']}:/etc/gitlab-runner "
            f"-v /var/run/docker.sock:/var/run/docker.sock "
            f"{opts['runner_image']}"
        )
        code, _, err = ssh.run(cmd, stream=True)
        if code != 0:
            raise click.ClickException(f"Could not start the runner container: {err}")

    # `concurrent` is global config, not part of `register`.
    ssh.run(
        f"docker exec {name} sh -c \"sed -i 's/^concurrent = .*/concurrent = "
        f"{opts['concurrent']}/' /etc/gitlab-runner/config.toml\" 2>/dev/null || true",
        stream=False,
    )
    click.echo(f"Runner container ready (concurrent={opts['concurrent']})")


# --------------------------------------------------------------------------- #
# register
# --------------------------------------------------------------------------- #
def register(ssh, config: dict, runner_cfg: dict | None = None,
             dry_run: bool = False) -> None:
    """Create a runner through operations.do and register the droplet container against it."""
    opts = settings(runner_cfg)
    scope = opts["scope"].strip().lower()
    if scope not in ("project", "group"):
        raise click.ClickException(
            f"[runner] scope = {scope!r} is not valid. Use 'project' or 'group'."
        )
    group_ref = opts["group"].strip()
    if scope == "group" and not group_ref:
        raise click.ClickException(
            "[runner] scope = group requires `group = <full path or id>`, "
            "e.g. group = pamfilico"
        )

    tag_list = [t.strip() for t in opts["tags"].split(",") if t.strip()]
    run_untagged = _truthy(opts["run_untagged"])
    if not run_untagged and not tag_list:
        raise click.ClickException(
            "[runner] run_untagged = false requires at least one entry in `tags`, "
            "otherwise the runner can never match a job."
        )

    api, path = _ops(config)
    state = api.sdk.gitlab.runners.state()
    binding = state.get("binding") or {}
    owner_label = group_ref if scope == "group" else (binding.get("project_path")
                                                      or binding.get("project_id"))
    description = _description(opts, state)

    existing = [r for r in _own_runners(state, opts)
                if (r.get("description") or "") == description]
    if existing:
        click.echo(f"A runner named '{description}' already exists "
                   f"(id {existing[0]['id']}) — skipping creation")
        if not _container_running(ssh, opts["container"]):
            click.echo("…but its container is not running. `runner install` first, "
                       "or `runner remove` then re-register.")
        return

    body = {"name": description, "scope": scope, "tags": tag_list,
            "run_untagged": run_untagged}
    if scope == "group":
        body["group"] = group_ref
    else:
        # Locked to this project: a droplet paid for by one app should not
        # silently start running another project's pipelines.
        body["locked"] = True
    click.echo(f"Registering a {scope} runner for {owner_label} through operations.do")
    if dry_run:
        click.echo(f"[dry-run] POST {path} {json.dumps(body)}")
        return

    created = api.sdk.gitlab.runners.create(body) or {}
    auth_token = created.get("token")
    if not auth_token:
        raise click.ClickException(
            "operations.do created no runner token — the connector's GitLab token needs "
            "the create_runner scope."
        )
    click.echo(f"Created runner id={created.get('id')} '{description}'")

    tag_arg = f"--tag-list '{','.join(tag_list)}' " if tag_list else ""
    socket_arg = (
        "--docker-volumes /var/run/docker.sock:/var/run/docker.sock "
        f"--docker-volumes {BUILDS_DIR}:{BUILDS_DIR} "
        if _truthy(opts["docker_socket"]) else ""
    )
    cmd = (
        f"docker exec {opts['container']} gitlab-runner register --non-interactive "
        f"--url '{opts['url']}' --token '{auth_token}' "
        f"--executor '{opts['executor']}' --docker-image '{opts['image']}' "
        f"{'--docker-privileged ' if _truthy(opts['privileged']) else ''}"
        f"--docker-volumes /cache "
        f"{socket_arg}"
        f"{tag_arg}"
        f"--description '{description}'"
    )
    code, _, err = ssh.run(cmd, stream=True)
    if code != 0:
        raise click.ClickException(f"gitlab-runner register failed: {err}")
    configure(ssh, config, runner_cfg)
    click.echo("Registered. Run `gitlab runner use local` to route the pipeline here.")


# --------------------------------------------------------------------------- #
# use — the switch
# --------------------------------------------------------------------------- #
def use(config: dict, mode: str, runner_cfg: dict | None = None,
        dry_run: bool = False) -> None:
    """Point the pipeline at the droplet runner or at GitLab's shared ones.

    One call to operations.do, which flips ``shared_runners_enabled`` and pauses or
    resumes the project's own runners in the order that never leaves a job with no
    runner (resume before disabling shared; enable shared before pausing).
    """
    mode = mode.lower().strip()
    if mode not in ("cloud", "local"):
        raise click.UsageError("mode must be 'cloud' or 'local'")

    api, path = _ops(config)
    if dry_run:
        state = api.sdk.gitlab.runners.state()
        own = [r for r in (state.get("runners") or []) if r.get("runner_type") == "project_type"]
        click.echo(f"[dry-run] shared_runners_enabled -> {mode == 'cloud'}")
        for r in own:
            click.echo(f"[dry-run] runner {r['id']} paused -> {mode == 'cloud'}")
        return

    state = api.sdk.gitlab.runners.set_routing(mode) or {}
    want_shared = bool(state.get("shared_runners_enabled"))
    click.echo(f"Mode set to {mode.upper()}.")
    click.echo("  shared runners: " + ("enabled" if want_shared else "disabled"))
    click.echo("  droplet runner: " + ("paused" if mode == "cloud" else "active"))


# --------------------------------------------------------------------------- #
# remove
# --------------------------------------------------------------------------- #
def remove(ssh, config: dict, runner_cfg: dict | None = None,
           keep_container: bool = False) -> None:
    """Unregister the droplet runner (through operations.do) and drop its container."""
    opts = settings(runner_cfg)
    api, path = _ops(config)
    state = api.sdk.gitlab.runners.state()
    description = _description(opts, state)

    for r in _own_runners(state, opts):
        if (r.get("description") or "") == description:
            api.sdk.gitlab.runners.delete(r['id'])
            click.echo(f"Deleted runner id={r['id']}")

    if not keep_container:
        ssh.run(f"docker rm -f {opts['container']} >/dev/null 2>&1 || true", stream=False)
        click.echo(f"Removed container '{opts['container']}'")

    click.echo("Re-enable GitLab's runners with `gitlab runner use cloud` if you have not already.")
    click.echo("Disk left behind by CI is NOT freed by this — run "
               "`operationsdo gitlab runner reclaim` (adsapp's droplet held 44GB of it).")


# --------------------------------------------------------------------------- #
# reclaim — give back what CI took, without touching what is serving traffic
# --------------------------------------------------------------------------- #
#: What a runner leaves behind, and why `remove` alone is not enough.
#:
#: With `docker_socket = true` the build cache is PERSISTENT — that is the whole
#: point, it is what makes `--cache-from` hit between pipelines. It is also
#: unbounded. Deleting the runner does not delete it: adsapp's droplet was
#: left holding 39.4 GB of build cache and 7.7 GB of unreferenced images after
#: its runner was removed, on a 96 GB disk that was 69% full and whose
#: crawlerapp_backend health check was timing out.
#:
#: Deliberately NOT `operationsdo cleanup`, which stops and removes every container and
#: image — correct before a redeploy, catastrophic on a box that is serving
#: traffic right now. This one is safe to run on live production:
#:
#:   * running containers and their images are never touched;
#:   * VOLUMES are never touched — that is data, and 272 MB of "reclaimable"
#:     volume is not worth one deleted database;
#:   * only the build cache, unreferenced images, stopped containers and unused
#:     networks are removed.
_RECLAIM_SCRIPT = r"""
set -e
echo "BEFORE"; docker system df
echo "---"
docker builder prune -af 2>&1 | tail -1
docker image prune -af --filter "until=%(image_age)s" 2>&1 | tail -1
docker container prune -f 2>&1 | tail -1
docker network prune -f 2>&1 | tail -1
echo "---"
echo "AFTER"; docker system df
df -h / | tail -1
"""


def reclaim(ssh, config: dict, runner_cfg: dict | None = None,
            image_age: str = "6h", dry_run: bool = False) -> None:
    """Reclaim the disk a runner leaves behind. Safe on a live droplet."""
    opts = settings(runner_cfg)

    if dry_run:
        code, out, _ = ssh.run("docker system df", stream=False)
        click.echo(out or "")
        click.echo(click.style(
            "[dry-run] would prune: build cache (all), images unreferenced for "
            f"{image_age}, stopped containers, unused networks.\n"
            "          would NOT touch: running containers, their images, or any volume.",
            fg="yellow"))
        return

    # A runner still running would immediately refill what we free, and its own
    # job containers would be caught by the container prune mid-build.
    if _container_running(ssh, opts["container"]):
        click.echo(click.style(
            f"! '{opts['container']}' is still running. Reclaiming now would "
            "delete the cache it is about to reuse, and could remove a job "
            "container mid-build. Stop it first, or use `runner cache --prune` "
            "to trim within the configured ceiling instead.", fg="yellow"))
        raise click.ClickException("Runner is running; refusing to reclaim.")

    code, out, err = ssh.run(_RECLAIM_SCRIPT % {"image_age": image_age}, stream=True)
    if code != 0:
        raise click.ClickException(f"reclaim failed: {err}")
    click.echo(click.style("✓ ", fg="green") +
               "reclaimed. Volumes and running containers were not touched.")


# --------------------------------------------------------------------------- #
# configure — apply the rc's [runner] section to an ALREADY registered runner
# --------------------------------------------------------------------------- #
#: Edits /etc/gitlab-runner/config.toml in place on the droplet.
#:
#: `gitlab-runner register` can only set these at creation time, so without this
#: the only way to change `image`, `concurrent` or the job volumes on a live
#: runner is to unregister and re-register it — which burns the runner's
#: authentication token and briefly leaves the project with no runner at all.
#: A section-aware line edit keeps every key the CLI does not own (the auth
#: token above all) exactly as gitlab-runner wrote it.
_CONFIGURE_SCRIPT = r'''
import sys, json, shutil, os

cfg = sys.argv[1]
want = json.loads(sys.argv[2])

with open(cfg) as fh:
    lines = fh.read().splitlines()

shutil.copyfile(cfg, cfg + ".bak")

DOCKER_KEYS = {"image": want["image"], "privileged": want["privileged"],
               "volumes": want["volumes"]}
RUNNER_KEYS = {"environment": want["environment"]}

out, section, seen = [], "", set()

def flush(section_name, keys, indent):
    """Append any key of `keys` that the section did not already contain."""
    for k, v in keys.items():
        if (section_name, k) not in seen and v is not None:
            out.append(f"{indent}{k} = {v}")

for raw in lines:
    stripped = raw.strip()
    if stripped.startswith("["):
        # leaving a section -> add whatever it was missing
        if section == "[runners.docker]":
            flush(section, DOCKER_KEYS, "    ")
        elif section == "[[runners]]":
            flush(section, RUNNER_KEYS, "  ")
        section = stripped
        out.append(raw)
        continue

    key = stripped.split("=", 1)[0].strip() if "=" in stripped else None

    if section == "" and key == "concurrent":
        out.append(f"concurrent = {want['concurrent']}")
        seen.add(("", "concurrent"))
        continue
    if section == "[runners.docker]" and key in DOCKER_KEYS:
        if DOCKER_KEYS[key] is not None:
            out.append(f"    {key} = {DOCKER_KEYS[key]}")
            seen.add((section, key))
            continue
    if section == "[[runners]]" and key in RUNNER_KEYS:
        if RUNNER_KEYS[key] is not None:
            out.append(f"  {key} = {RUNNER_KEYS[key]}")
            seen.add((section, key))
            continue
    out.append(raw)

# EOF closes the final section too
if section == "[runners.docker]":
    flush(section, DOCKER_KEYS, "    ")
elif section == "[[runners]]":
    flush(section, RUNNER_KEYS, "  ")

if ("", "concurrent") not in seen:
    out.insert(0, f"concurrent = {want['concurrent']}")

with open(cfg, "w") as fh:
    fh.write("\n".join(out) + "\n")
print("OK")
'''


#: With the host socket, a job's `docker compose` bind mounts (`./backends/app:/code`) are
#: resolved by the HOST daemon, so the checkout must exist at the same path on the host.
#: Without this, the job's /builds is a runner volume, the host path is empty, and every
#: test stack that mounts its source starts with an empty /code.
BUILDS_DIR = "/builds"


def configure(ssh, config: dict, runner_cfg: dict | None = None) -> None:
    """Apply the rc's ``[runner]`` section to the registered runner, in place."""
    opts = settings(runner_cfg)
    name = opts["container"]

    if not _container_running(ssh, name):
        raise click.ClickException(
            f"Runner container '{name}' is not running — `runner install` first."
        )

    volumes = ["/cache"]
    environment: list[str] = []
    socket = _truthy(opts["docker_socket"])
    if socket:
        volumes.append("/var/run/docker.sock:/var/run/docker.sock")
        volumes.append(f"{BUILDS_DIR}:{BUILDS_DIR}")
        # Points the docker CLI *inside the job* at the mounted host socket, so
        # the job builds on the host daemon and inherits its caches. Set here
        # rather than in .gitlab-ci.yml on purpose: the pipeline then needs no
        # edit at all to move between this runner and GitLab's shared ones,
        # where the variable is simply absent and the dind service takes over.
        environment.append("DOCKER_HOST=unix:///var/run/docker.sock")

    want = {
        "concurrent": opts["concurrent"],
        "image": json.dumps(opts["image"]),
        "privileged": "true" if _truthy(opts["privileged"]) else "false",
        "volumes": json.dumps(volumes),
        "environment": json.dumps(environment) if environment else None,
    }

    import base64
    payload = base64.b64encode(_CONFIGURE_SCRIPT.encode()).decode()
    args = base64.b64encode(json.dumps(want).encode()).decode()
    cfg_path = f"{opts['config_dir']}/config.toml"
    cmd = (
        f"echo {payload} | base64 -d > /tmp/_ops_runner_cfg.py && "
        f"python3 /tmp/_ops_runner_cfg.py '{cfg_path}' "
        f"\"$(echo {args} | base64 -d)\" && rm -f /tmp/_ops_runner_cfg.py"
    )
    code, out, err = ssh.run(cmd, stream=False)
    if code != 0 or "OK" not in (out or ""):
        raise click.ClickException(f"Could not rewrite config.toml: {err or out}")

    ssh.run(f"docker restart {name} >/dev/null 2>&1 || true", stream=False)

    click.echo(f"Runner '{name}' configured:")
    click.echo(f"  concurrent   {opts['concurrent']}")
    click.echo(f"  job image    {opts['image']}")
    click.echo(f"  docker       {'HOST SOCKET (caches persist)' if socket else 'dind (caches discarded each job)'}")
    if socket:
        click.echo("  -> job containers share the host daemon; layer + BuildKit cache survive between pipelines")
        click.echo(f"  -> keep the build cache under control with `runner cache --prune` ({opts['build_cache_gb']}GB ceiling)")


# --------------------------------------------------------------------------- #
# cache — inspect / trim the persistent build cache
# --------------------------------------------------------------------------- #
def cache(ssh, config: dict, runner_cfg: dict | None = None,
          prune: bool = False) -> None:
    """Show the droplet's Docker disk usage; optionally trim the build cache."""
    opts = settings(runner_cfg)

    click.echo("Disk:")
    ssh.run("df -h / | tail -1", stream=True)
    # Memory, not just disk: whether a box can BUILD is decided by RAM. A
    # Next.js production build wants ~2GB on its own, so a droplet with a few
    # hundred MB free will swap through the whole compile (or get OOM-killed)
    # no matter how much disk is free.
    click.echo("\nMemory:")
    ssh.run("free -m | head -3", stream=True)
    click.echo("\nDocker:")
    ssh.run("docker system df", stream=True)

    if not prune:
        click.echo("\n(Run with --prune to trim the build cache to the configured ceiling.)")
        return

    keep = opts["build_cache_gb"]
    click.echo(f"\nTrimming build cache to {keep}GB...")
    # --keep-storage, not a bare prune: the whole point of the cache is that it
    # survives. Dropping all of it would make the very next pipeline a cold
    # build again, which is the problem this exists to solve.
    code, out, err = ssh.run(
        f"docker builder prune -f --keep-storage {keep}GB 2>&1 | tail -3", stream=True
    )
    ssh.run("docker image prune -f >/dev/null 2>&1 || true", stream=False)
    click.echo("\nAfter:")
    ssh.run("df -h / | tail -1", stream=True)
