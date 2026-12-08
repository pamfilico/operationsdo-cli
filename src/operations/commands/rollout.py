"""Health-gated deploys with automatic rollback (``operationsdo stack deploy --rollout``).

The problem it solves
---------------------
A plain ``operationsdo stack deploy`` runs ``docker compose down`` and then ``up``. That is a
guaranteed outage for as long as the new images take to pull and boot, and if the
new build is broken the site simply stays broken until a human notices and
redeploys the previous commit by hand.

``--rollout`` changes three things:

1. **No ``down``.** Compose recreates only the containers whose image or config
   actually changed, so the outage window shrinks to one container restart.
2. **The deploy is gated on health.** ``docker compose up --wait`` blocks until
   every service with a healthcheck reports healthy and exits non-zero if they do
   not, and the configured ``HEALTHCHECK_URLS`` are then checked over the public
   internet. Either failing means the release failed.
3. **A failed release rolls itself back.** The last release that passed both
   gates is recorded on the droplet; on failure the previous tag is redeployed
   and re-verified automatically.

What it is NOT
--------------
This is **automatic recovery, not zero-downtime**. Compose replaces a container
in place, so during a failed rollout the service is down from the moment the bad
container starts until the rollback finishes — bounded by ``--wait-timeout``
rather than by how long it takes someone to notice. True zero-downtime needs two
upstreams behind the reverse proxy (blue/green); see the README.

Requirements
------------
- Compose **v2.1.1+** on the droplet (for ``--wait``). Check with
  ``docker compose version``.
- **Healthchecks on the services that matter.** ``--wait`` can only gate on
  services that declare one; a service without a healthcheck counts as ready the
  moment it starts, which gates nothing.
- **Tagged images.** The compose file must reference ``:${IMAGE_TAG:-latest}``
  so a specific release can be pinned and an older one restored. Defaulting to
  ``latest`` keeps every non-rollout code path working unchanged.
"""

from __future__ import annotations

import click
import requests

from operations import disk, tenancy
from operations.commands import sync
from operations.compose_helpers import pubsub_worker_scale_flag
from operations.deploy_timing import phase as timing_phase

REQUIRED_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD", "DEPLOY_PATH"]

#: Where the last release that passed every gate is recorded, under DEPLOY_PATH.
LAST_GOOD_FILE = ".ops-last-good-tag"

#: Default seconds to wait for containers to report healthy.
DEFAULT_WAIT_TIMEOUT = 180

#: Free disk (GB) a release needs after the clean-up, or it is refused before anything changes.
DEFAULT_MIN_FREE_GB = 2


# ── state on the droplet ────────────────────────────────────────────────────────
def read_last_good(ssh, config) -> str | None:
    """Return the last tag that deployed AND verified, or ``None`` if unknown.

    ``None`` is normal on the first rollout of an app — it means there is no
    proven-good release to fall back to, which the caller must surface rather
    than silently treat as "nothing to do".
    """
    path = f"{config['DEPLOY_PATH']}/{LAST_GOOD_FILE}"
    _, out, _ = ssh.run(f"cat {path} 2>/dev/null || true", stream=False)
    tag = (out or "").strip()
    return tag or None


def write_last_good(ssh, config, tag: str) -> None:
    """Record ``tag`` as the last known-good release."""
    path = f"{config['DEPLOY_PATH']}/{LAST_GOOD_FILE}"
    ssh.run(f"printf '%s' {tag!r} > {path}", stream=False)


def running_image_tags(ssh, config) -> dict[str, str]:
    """Map container name -> image reference for what is running right now."""
    _, out, _ = ssh.run(
        "docker ps --format '{{.Names}}|{{.Image}}'", stream=False
    )
    tags: dict[str, str] = {}
    for line in (out or "").strip().splitlines():
        if "|" in line:
            name, image = line.split("|", 1)
            tags[name.strip()] = image.strip()
    return tags


# ── the two gates ───────────────────────────────────────────────────────────────
def _compose_base(config, registry: bool) -> str:
    compose_file = config.get(
        "COMPOSE_FILE_REGISTRY" if registry else "COMPOSE_FILE", "docker-compose.yml"
    )
    env_file = config.get("ENV_FILE", ".env")
    # A tenant pulls with its OWN registry credential (tenancy.docker_env); exported, so the
    # sequential `docker pull` loop inherits it too.
    docker_env = tenancy.docker_env(config)
    export = f"export {docker_env.strip()} && " if docker_env else ""
    return (
        f"cd {config['DEPLOY_PATH']} && {export}"
        f"docker compose --env-file {env_file} -f {compose_file}"
    )


def compose_up_timeout(config, wait_timeout: int) -> int:
    """Hard ceiling (seconds) for the whole remote ``docker compose up`` — pull + recreate + health
    wait. ``--wait-timeout`` only bounds the HEALTH wait, not the image pull: ``--pull always`` does
    a registry manifest check per image with no timeout of its own, so a throttled registry (or a
    full disk that can't accept new layers) wedges the ``up`` forever and the deploy never returns.
    Wrapping the remote command in ``timeout`` turns that into a bounded non-zero exit the rollout
    can act on. Default = the health budget + 900 s of pull headroom; override with
    ``COMPOSE_UP_TIMEOUT_SECONDS`` in the rc."""
    override = str(config.get("COMPOSE_UP_TIMEOUT_SECONDS", "")).strip()
    if override:
        try:
            return max(60, int(override))
        except ValueError:
            pass
    return max(int(wait_timeout) + 900, 900)


def _truthy(value) -> bool:
    return str(value or "").strip().lower() in ("1", "true", "yes", "on")


def compose_up_no_wait(ssh, config, tag: str, *, registry: bool) -> int:
    """Best-effort `compose up -d` with no health gate — used to un-wedge a stack.

    A failed `up --wait` can leave every container in **Created**: compose made them
    and then gave up waiting, so nothing is running and the site is dark. That is not
    "left as-is for inspection", it is an outage, and on a first release there is no
    last-known-good tag to fall back to. Starting them without the gate at least
    restores service so the operator is debugging a running stack, not a dead one.
    """
    base = _compose_base(config, registry)
    scale = pubsub_worker_scale_flag(config)
    prefix = f"IMAGE_TAG={tag} docker compose"
    cmd = f"{base.replace('docker compose', prefix, 1)} up -d{scale}"
    if tenancy.is_shared(ssh, config):
        cmd = tenancy.locked(cmd, config)
    exit_code, _, _ = ssh.run(cmd, stream=True)
    return exit_code


#: compose_up_wait's exit code when an image could not be pulled (nothing was recreated).
PULL_FAILED = 3

#: … and when the pull stopped because the disk is full (28 = ENOSPC). Not retried: it would fail the same way.
DISK_FULL = 28


def pull_images_sequentially(ssh, config, tag: str, *, timeout_s: int) -> int:
    """Pull each DISTINCT image of the compose file once, one at a time, before ``up``.

    ``up --pull always`` pulls per SERVICE, all at once. A suite runs one image under several
    services (backend, its worker, the jobs worker…), so the box downloads and extracts the SAME
    layers several times in parallel. On a 2-vCPU droplet that starves when a big layer changes
    (a dependency bump rewrites the ~GB poetry layer): ads.example's deploy:suite stalled this way
    on 2026-10-09 and again on 2026-11-24, both times cancelled by the ``up`` timeout with the new
    backend image never landing. Pulling sequentially costs one download per changed image and
    is a quick manifest no-op for the unchanged ones.

    Bounded as a whole by ``timeout_s`` (exit 124 when it fires, like ``up``); ``-k`` kills a pull
    that ignores the TERM. Returns the exit code; non-zero stops the release before anything is
    recreated, so the running stack is untouched.
    """
    base = _compose_base(config, registry=True)
    prefix = f"IMAGE_TAG={tag} docker compose"
    list_images = f"{base.replace('docker compose', prefix, 1)} config --images"
    # The tenant's DOCKER_CONFIG must reach the pull loop: the export inside `base` only lives in
    # the $(…) subshell that lists the images (2026-12-05: every tenant pull was "access forbidden").
    docker_env = tenancy.docker_env(config)
    export = f"export {docker_env.strip()}; " if docker_env else ""
    cmd = (
        f"set -o pipefail; {export}imgs=$({list_images} | sort -u) || exit 1; "
        f"timeout -k 30 {int(timeout_s)} sh -c 'for i in \"$@\"; do "
        f"s=$(date +%s); n=0; until e=$(docker pull -q \"$i\" 2>&1 >/dev/null); do echo \"$e\"; "
        f"case \"$e\" in *\"no space left on device\"*) exit {DISK_FULL};; esac; n=$((n+1)); "
        f"[ $n -ge {sync.CRED_RETRIES} ] && exit 1; echo \"retrying $i in {sync.CRED_RETRY_SLEEP}s\"; "
        f"sleep {sync.CRED_RETRY_SLEEP}; done; "
        f"echo \"pulled $i in $(( $(date +%s) - s ))s\"; done' _ $imgs"
    )
    click.echo("Pulling images one at a time (one download per distinct image)...")
    exit_code, _, _ = ssh.run(cmd, stream=True)
    return exit_code


def compose_up_wait(ssh, config, tag: str, *, registry: bool, wait_timeout: int) -> int:
    """Recreate changed containers at ``tag`` and block until healthy.

    IMAGE_TAG is exported in the SSH command rather than written into the env
    file: shell environment wins over ``--env-file`` for compose interpolation,
    so the pin applies without rewriting (and having to un-rewrite) ``.env.do``.

    The remote ``docker compose up`` is wrapped in ``timeout`` so a hung pull (slow registry / full
    disk) fails with exit 124 instead of wedging the deploy indefinitely — see
    :func:`compose_up_timeout`.
    """
    base = _compose_base(config, registry)
    scale = pubsub_worker_scale_flag(config)
    up_timeout = compose_up_timeout(config, wait_timeout)
    if registry:
        # Images first, one at a time (see pull_images_sequentially); then `up` never pulls.
        code = pull_images_sequentially(ssh, config, tag, timeout_s=up_timeout)
        if code == 124 or code == 137:   # timeout fired (137: killed by -k)
            return 124
        if code == DISK_FULL:
            return DISK_FULL
        if code != 0:
            return PULL_FAILED
    pull = "--pull never" if registry else ""
    # `timeout` wraps the docker compose invocation (the `cd` in `base` is instant); IMAGE_TAG must
    # stay in front so it's exported for compose interpolation. `-k 30`: compose can sit on a TERM
    # for many minutes while dockerd unwinds cancelled work; KILL it so the rollout gets to act.
    prefix = f"IMAGE_TAG={tag} timeout -k 30 {up_timeout} docker compose"
    cmd = (
        f"{base.replace('docker compose', prefix, 1)} "
        f"up -d {pull} --wait --wait-timeout {wait_timeout}{scale}"
    )
    if tenancy.is_shared(ssh, config):
        # One tenant recreates containers at a time; pulls above run unlocked.
        cmd = tenancy.locked(cmd, config)
    exit_code, _, _ = ssh.run(cmd, stream=True)
    return exit_code


def reclaim(ssh, config) -> float | None:
    """Remove old image versions (:mod:`operations.disk`); return the GB free afterwards, ``None`` if unknown.

    On a shared host only this tenant's images are candidates, under the host-wide lock. Never fails a deploy.
    """
    prefix = ""
    shared = tenancy.is_shared(ssh, config)
    if shared:
        prefix = str(config.get("REGISTRY_IMAGE") or "").strip().rstrip("/")
        if not prefix:
            click.echo("Reclaiming disk skipped: shared host and no REGISTRY_IMAGE to tell our images apart")
            return None
        prefix += "/"
    cmd = disk.reclaim_cmd(prefix)
    code, out, _ = ssh.run(tenancy.locked(cmd, config) if shared else cmd, stream=False)
    free = disk.free_gb(out)
    if code != 0 or free is None:
        if code != 0:
            click.echo(f"  ⚠ disk reclaim exited {code} (non-fatal)", err=True)
        return None
    click.echo(f"Disk: old image versions removed, {free[0]:.1f} GB free before, {free[1]:.1f} GB now")
    return free[1]


def prune_disk(ssh, config) -> None:
    """Reclaim disk around a release: BEFORE the pull, so a full disk cannot block its own clean-up, and after a
    healthy one, which leaves the new release and the one before it.

    Inside the deploy, NOT a host cron: a host crontab entry trips ``operationsdo droplet scan``'s tampering
    tripwire. ``DISABLE_IMAGE_PRUNE=1`` in the rc skips it.
    """
    if not _truthy(config.get("DISABLE_IMAGE_PRUNE")):
        reclaim(ssh, config)


def make_room(ssh, config) -> None:
    """Clean before the pull and refuse a release the disk cannot hold, while nothing has changed yet."""
    if _truthy(config.get("DISABLE_IMAGE_PRUNE")):
        return
    free = reclaim(ssh, config)
    try:
        need = float(str(config.get("ROLLOUT_MIN_FREE_GB") or DEFAULT_MIN_FREE_GB))
    except ValueError:
        need = DEFAULT_MIN_FREE_GB
    if free is not None and free < need:
        raise click.ClickException(
            f"The droplet's disk is full: {free:.1f} GB free after removing old images, a release needs {need:g} GB "
            "(ROLLOUT_MIN_FREE_GB). Nothing was changed; the site keeps running its current release. "
            "See what uses it with `operationsdo droplet status`."
        )


def failing_health_urls(config) -> list[str]:
    """Return the HEALTHCHECK_URLS that are not answering < 400."""
    urls = [u.strip() for u in config.get("HEALTHCHECK_URLS", "").split(",") if u.strip()]
    bad = []
    for url in urls:
        try:
            resp = requests.get(url, timeout=15, allow_redirects=False)
            if resp.status_code >= 400:
                bad.append(f"{url} [{resp.status_code}]")
        except Exception as exc:  # noqa: BLE001 — any failure means "not serving"
            bad.append(f"{url} [{type(exc).__name__}]")
    return bad


# ── orchestration ───────────────────────────────────────────────────────────────
def reload_edge(ssh, config, *, registry: bool) -> None:
    """Gracefully reload the EDGE reverse proxy's config in place — NO container recreate.

    The edge (Caddy) must be PINNED so a rollout never recreates it (a recreated edge drops every
    connection → 000). But then a changed Caddyfile that was just synced is not picked up, because
    the edge container was untouched. So after a healthy rollout, reload the edge's config live.

    Opt-in via ``EDGE_SERVICE`` (compose service name, e.g. ``caddy``); the reload command defaults
    to Caddy's graceful ``caddy reload`` and is overridable with ``EDGE_RELOAD_CMD``. Caddy validates
    the new config before swapping, so a broken Caddyfile keeps the old one serving — never an outage.
    A non-zero reload is surfaced as a warning, not a hard failure (the app rollout already passed).
    """
    if tenancy.is_shared(ssh, config):
        return   # the host's edge: install_edge_site() handles it
    svc = (config.get("EDGE_SERVICE") or "").strip()
    if not svc:
        return
    reload_cmd = (config.get("EDGE_RELOAD_CMD") or "caddy reload --config /etc/caddy/Caddyfile").strip()
    base = _compose_base(config, registry)
    click.echo(f"Edge: graceful config reload of '{svc}' (no recreate)")
    code, _, err = ssh.run(f"{base} exec -T {svc} {reload_cmd}", stream=True)
    if code != 0:
        click.echo(f"  ⚠ edge reload exited {code}; edge keeps its previous config: {err}", err=True)


def install_edge_site(ssh, config) -> bool:
    """Shared host: put this tenant's EDGE_SITE into the host edge. True when it is live.

    Validated against the whole edge config before the reload; any failure restores the previous
    site file, so one tenant's broken Caddy snippet never takes the neighbours' sites down.
    """
    cmd = tenancy.edge_install_cmd(config)
    if cmd is None:
        return True
    click.echo(f"Edge: installing {config['EDGE_SITE']} as {tenancy.slug(config)}.caddy on the host edge")
    _, out, err = ssh.run(tenancy.locked(cmd, config), stream=False)
    if "EDGE_OK" in (out or ""):
        click.echo("  ✓ edge validated + reloaded")
        return True
    click.echo(f"  ✗ edge site rejected; the previous one was restored: {(out or err or '').strip()[-400:]}", err=True)
    return False


def run(
    ssh,
    config,
    *,
    tag: str,
    registry: bool = True,
    wait_timeout: int = DEFAULT_WAIT_TIMEOUT,
    verify_http: bool = True,
) -> None:
    """Deploy ``tag``; on failure restore the last known-good release.

    Raises ``ClickException`` if the release failed, whether or not the rollback
    succeeded — a rolled-back deploy is still a failed deploy and CI must see it.
    """
    last_good = read_last_good(ssh, config)
    click.echo(f"Rollout: {last_good or '(no recorded good release)'} -> {tag}")
    if tenancy.is_shared(ssh, config) and not install_edge_site(ssh, config):
        # Before any container changes: a site the edge refuses would make this release unreachable.
        raise click.ClickException(
            "The host edge refused this tenant's EDGE_SITE (caddy validate failed); nothing was "
            "deployed and the previous site file is serving. Fix the Caddy snippet and re-run."
        )

    def _attempt(candidate: str) -> list[str]:
        """Deploy candidate; return a list of problems (empty == healthy)."""
        code = compose_up_wait(
            ssh, config, candidate, registry=registry, wait_timeout=wait_timeout
        )
        if code == 124:
            return [
                f"image pull or compose up timed out after {compose_up_timeout(config, wait_timeout)}s — "
                "a pull wedged (slow registry or a full disk that can't accept new layers). Check "
                "`df -h /` on the droplet; `operationsdo droplet reclaim` if full."
            ]
        if code == DISK_FULL:
            return ["the droplet's disk is full, the new images do not fit — nothing was recreated; the running "
                    "stack is untouched. See what uses it: `operationsdo droplet status`"]
        if code == PULL_FAILED:
            return ["an image could not be pulled (registry auth or a missing tag) — "
                    "nothing was recreated; the running stack is untouched"]
        if code != 0:
            return [f"compose up --wait exited {code} (containers never became healthy)"]
        if not verify_http:
            return []
        bad = failing_health_urls(config)
        return [f"health URL not serving: {b}" for b in bad]

    if registry:
        make_room(ssh, config)

    with timing_phase("rollout_deploy", category="network"):
        problems = _attempt(tag)

    if not problems:
        write_last_good(ssh, config, tag)
        prune_disk(ssh, config)
        reload_edge(ssh, config, registry=registry)
        click.echo(f"\n✓ Release {tag} is healthy and recorded as last-known-good.")
        return

    click.echo("\n✗ Release failed:", err=True)
    for p in problems:
        click.echo(f"    {p}", err=True)

    if not last_good:
        # No rollback target. Note what "left as-is" actually means: a failed
        # `up --wait` commonly leaves every container in **Created**, so the site is
        # DOWN, not merely unverified.
        #
        # Restoring service is opt-in (ROLLOUT_START_ON_FAILURE=1 in the rc). Default
        # stays hands-off: this path deliberately does not redeploy anything on its
        # own, so an operator inspecting a wedged first release finds it untouched.
        if _truthy(config.get("ROLLOUT_START_ON_FAILURE")):
            click.echo("\nROLLOUT_START_ON_FAILURE=1 — starting the containers without "
                       "the health gate so the stack is at least serving...", err=True)
            compose_up_no_wait(ssh, config, tag, registry=registry)
            still_bad = failing_health_urls(config) if verify_http else []
            if not still_bad:
                raise click.ClickException(
                    f"Release {tag} did not pass the health gate and there is NO recorded "
                    "last-known-good release. The containers were started without the gate "
                    "and the health URLs are serving — the site is up, but this release is "
                    "UNVERIFIED. Check `operationsdo droplet logs` before trusting it."
                )
            raise click.ClickException(
                f"Release {tag} failed, there is NO last-known-good release, and starting "
                f"the containers anyway did not help — the site is STILL DOWN "
                f"({len(still_bad)} health URL(s) failing). Investigate now: `operationsdo droplet logs`."
            )
        raise click.ClickException(
            f"Release {tag} failed and there is NO recorded last-known-good release "
            "to roll back to. Containers may be left in `Created` — i.e. THE SITE MAY BE "
            "DOWN, not just unverified. Check `operationsdo droplet status`; `operationsdo droplet logs` to see why; then "
            "either deploy a known-good tag or set ROLLOUT_START_ON_FAILURE=1 in the rc "
            "to have operationsdo stack start them without the health gate."
        )

    if last_good == tag:
        raise click.ClickException(
            f"Release {tag} failed and it is also the recorded last-known-good tag, "
            "so rolling back would redeploy the same thing. Left as-is."
        )

    click.echo(f"\nRolling back to {last_good}...", err=True)
    with timing_phase("rollout_rollback", category="network"):
        rollback_problems = _attempt(last_good)

    if rollback_problems:
        for p in rollback_problems:
            click.echo(f"    {p}", err=True)

        # ASK before declaring an outage. A failure this early — a pull denied, a
        # registry 403 — aborts `compose up` BEFORE any container is recreated, so
        # the previous release is still running and serving. Saying "the site is
        # down" there sends someone to an incident that is not happening, and it
        # is the difference between a calm retry and a 2am panic. It said exactly
        # that once while operations.do was answering 200 with a healthy database.
        still_bad = failing_health_urls(config) if verify_http else []
        if not still_bad:
            raise click.ClickException(
                f"Release {tag} failed and the rollback to {last_good} did not pass "
                "the gate either — but every health URL is still serving.\n"
                "The likely cause is a failure BEFORE any container was replaced (a "
                "denied image pull, a registry 403), so the previous release is "
                "still up. THE SITE IS NOT DOWN.\n"
                "Fix the cause and re-run; check `operationsdo droplet logs` if you want to be sure."
            )
        raise click.ClickException(
            f"Release {tag} failed AND the rollback to {last_good} did not come back "
            f"healthy, and {len(still_bad)} health URL(s) are failing: "
            f"{'; '.join(still_bad)}.\n"
            "The site IS down — investigate now (`operationsdo droplet logs`, `operationsdo droplet status`)."
        )

    raise click.ClickException(
        f"Release {tag} failed; rolled back to {last_good}, which is healthy. "
        "The site is serving the previous release."
    )


def rollback(ssh, config, *, to: str | None = None, registry: bool = True,
             wait_timeout: int = DEFAULT_WAIT_TIMEOUT) -> None:
    """Manually restore a release — the last known-good one unless ``to`` is given."""
    target = to or read_last_good(ssh, config)
    if not target:
        raise click.ClickException(
            "No tag given and no recorded last-known-good release. "
            "Pass --to <tag> explicitly."
        )
    click.echo(f"Rolling back to {target}...")
    code = compose_up_wait(ssh, config, target, registry=registry, wait_timeout=wait_timeout)
    if code != 0:
        raise click.ClickException(f"Rollback to {target} did not become healthy (exit {code}).")
    bad = failing_health_urls(config)
    if bad:
        raise click.ClickException("Rollback deployed but health URLs failing: " + "; ".join(bad))
    write_last_good(ssh, config, target)
    click.echo(f"✓ Rolled back to {target}; recorded as last-known-good.")
