"""Click CLI for operations deployment tool."""

import subprocess
from pathlib import Path

import click

from operations import disk, tenancy

from operations import gitlab_access
from operations.config import find_config, load_config, load_deployment_description, load_images, validate
from operations.deploy_timing import init as init_timing, phase as timing_phase
from operations.context import _open_ssh, _require_config  # noqa: F401 — re-exported for command modules
from operations.commands.gitlab_runner import runner_alias
from operations.commands import exec_in, cleanup, sync, upload_env, restart, start, logs, registry, certs, setup, deploy, rollout, ci_vars, transfer_images, upsert_var, compare_var, harden, verify, setup_key, scan, rotate_env, rotate_key, mask_vars, block_ip, schedule_security, fleet, protect_branch, capacity
from operations.commands.preflight import run_preflight, BUILD_CHECKS, DEPLOY_CHECKS, ALL_CHECKS
from operations.commands import init_config
from operations.commands.dns import dns_group
from operations.commands.api_health import api_health_group
from operations.commands.health import health_group
from operations.commands.api_droplets import api_droplets_group
from operations.commands.droplets import droplet_group
from operations.commands.do_snapshots import do_group
import operations.commands.do_backups  # noqa: F401,E402 — registers `do backups`
from operations.commands.apps import apps_group
from operations.commands.databases import databases_group
from operations.commands.redis import redis_group
from operations.commands.rc import rc_group
from operations.commands.appspec import appspec_group
from operations.commands.queue import queue_group
from operations.commands.spaces import spaces_group
from operations.commands.crypto_keys import crypto_group
from operations.commands.client_sync import client_group
from operations.commands.host import host_group
from operations.commands.gitlab import gitlab_group
from operations.commands.smtp2go import smtp2go_group
from operations.commands.digitalocean import digitalocean_group
from operations.commands import digitalocean_spaces  # noqa: F401  (attaches `spaces` to it)
from operations.commands.run import run_cmd
from operations.commands.cicd import cicd_group
from operations.commands.doctor import doctor_cmd
from operations.commands.update import maybe_print_update_notice, update_cmd

SSH_KEYS = ["DROPLET_IP", "DROPLET_USER", "DROPLET_PASSWORD"]


def _preflight_kwargs(ctx, **extra):
    """Common kwargs for run_preflight, including resolved -c config path."""
    path = find_config(ctx.obj.get("config_path"), ctx.obj.get("target", "production"))
    kw = {
        "dry_run": ctx.obj["dry_run"],
        "verbose": ctx.obj["verbose"],
        "config_path": str(path),
        "target": ctx.obj.get("target", "production"),
    }
    kw.update(extra)
    return kw


@click.group()
@click.option("--target", "-t", default="production", help="Config section to use.")
@click.option("--config", "-c", "config_path", default=None, help="Path to .operationsdorc file.")
@click.option("--dry-run", is_flag=True, help="Print commands without executing.")
@click.option("--verbose", "-v", is_flag=True, help="Show extra output.")
@click.option(
    "--timing",
    is_flag=True,
    help="Log per-phase durations to the console and a timing log (path: OPERATIONSDO_TIMING_LOG).",
)
@click.option("--preflight", is_flag=True, help="Run preflight checks before the command.")
@click.pass_context
def cli(ctx, target, config_path, dry_run, verbose, timing, preflight):
    """operationsdo - deployment and server management CLI.

    Reads configuration from .operationsdorc (INI-style) and executes
    deployment, monitoring, and maintenance commands against a remote
    DigitalOcean droplet over SSH. Commands are grouped by what they act on:
    `operationsdo droplet verify`, `operationsdo stack deploy`, `operationsdo gitlab ci-vars`.
    The old flat names (`verify`, `deploy`, ...) still work as hidden aliases.
    """
    ctx.ensure_object(dict)
    ctx.obj["dry_run"] = dry_run
    ctx.obj["verbose"] = verbose
    ctx.obj["timing"] = timing
    ctx.obj["preflight"] = preflight
    ctx.obj["target"] = target
    ctx.obj["config_path"] = config_path
    init_timing(enabled=timing, project=Path.cwd().name)
    # Once a day, on a terminal: say when a newer release exists (operations.commands.update).
    maybe_print_update_notice(ctx.invoked_subcommand)
    # Defer config loading — commands that don't need it (e.g. init) skip it.
    path = find_config(config_path, target)
    if path.exists():
        ctx.obj["config"] = load_config(path, target)
    else:
        ctx.obj["config"] = None
        ctx.obj["_config_path"] = path

    if preflight and ctx.obj["config"] is not None:
        run_preflight(
            ctx.obj["config"], ALL_CHECKS,
            ssh_factory=lambda: _open_ssh(ctx.obj["config"], dry_run, verbose),
            **_preflight_kwargs(ctx),
        )


cli.add_command(dns_group)
cli.add_command(api_health_group)
cli.add_command(api_droplets_group)
cli.add_command(droplet_group)
cli.add_command(do_group)
# DigitalOcean-API-backed groups (no operations.do SDK endpoint exists for
# these resources). They replace the last `doctl` calls in the deploy runbook.
cli.add_command(apps_group)
cli.add_command(databases_group)
# Spaces is half DigitalOcean API (keys) and half S3 (buckets); see the module.
cli.add_command(spaces_group)
# The master encryption key. A file on the droplet, never the rc — see the module.
cli.add_command(crypto_group)
# Keep an app's rc and its operations.do client in step, both directions.
cli.add_command(client_group)
cli.add_command(host_group)
# GitLab through operations.do: the token lives there, not in this rc.
cli.add_command(gitlab_group)
cli.add_command(smtp2go_group)
# One app by its operations.do identity: operationsdo app <client> <subapp> logs --prod|--dev
cli.add_command(digitalocean_group)
# Local stacks from rc sections: operationsdo run --dev | --staging-local
cli.add_command(run_cmd)
# Which CI/CD steps this project runs — the rc's optional [cicd] section
cli.add_command(cicd_group)

# This machine, not the repo: what is installed, what is missing, how to get it; and self-update.
cli.add_command(doctor_cmd)
cli.add_command(update_cmd)

# Redis/Valkey clusters ask different questions than Postgres ones.
cli.add_command(redis_group)

# The rc file itself: version, deployment mode, [app] block.
cli.add_command(rc_group)
# Is this repo's setup sound — rc, droplet, … one subject at a time (operations.commands.health)
cli.add_command(health_group)
cli.add_command(queue_group)
cli.add_command(appspec_group)
from operations.commands.secrets_cmd import secrets_group  # noqa: E402
cli.add_command(secrets_group)
from operations.commands.admin import admin_group  # noqa: E402
cli.add_command(admin_group)


@cli.command("harden")
@click.argument("modules", nargs=-1)
@click.option("--check", is_flag=True, help="Read-only: report current state, change nothing.")
@click.pass_context
def cmd_harden(ctx, modules, check):
    """Apply the [security] hardening baseline from the rc over SSH.

    Runs every enabled [[module]] under [security] (fail2ban, ufw, secrets, ssh), or only the
    ones you name: `operationsdo droplet harden fail2ban ufw`. Use --check to report state, --dry-run to preview.
    """
    harden.run(ctx, list(modules), check=check)


@cli.command("ssh-password")
@click.argument("state", type=click.Choice(["on", "off"]))
@click.pass_context
def cmd_ssh_password(ctx, state):
    """Toggle SSH PasswordAuthentication on/off on the droplet (guarded).

    `off` refuses unless /root/.ssh/authorized_keys is non-empty, so it can't lock you out. It
    normalizes the setting across /etc/ssh/sshd_config and its drop-ins (so ordering can't override
    it), reloads sshd, and prints the effective value from `sshd -T`.
    """
    config = _require_config(ctx)
    validate(config, SSH_KEYS)
    tenancy.refuse_host_owned("ssh-password", config)
    val = "yes" if state == "on" else "no"
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        tenancy.refuse_host_owned("ssh-password", config, ssh)
        if state == "off" and not ctx.obj["dry_run"]:
            _, out, _ = ssh.run(
                "test -s /root/.ssh/authorized_keys && echo has_keys || echo no_keys", stream=False
            )
            if "has_keys" not in out:
                raise click.ClickException(
                    "Refusing: /root/.ssh/authorized_keys is empty — turning password auth off "
                    "would lock you out. Install a deploy key first (DROPLET_SSH_KEY_B64)."
                )
        script = (
            f"sed -ri 's/^[#[:space:]]*PasswordAuthentication.*/PasswordAuthentication {val}/' /etc/ssh/sshd_config; "
            f"grep -qiE '^[[:space:]]*PasswordAuthentication' /etc/ssh/sshd_config || echo 'PasswordAuthentication {val}' >> /etc/ssh/sshd_config; "
            f"for f in /etc/ssh/sshd_config.d/*.conf; do [ -e \"$f\" ] && sed -ri 's/^[#[:space:]]*PasswordAuthentication.*/PasswordAuthentication {val}/' \"$f\"; done; "
            "sshd -t && systemctl reload ssh && printf 'effective: ' && sshd -T | grep -i '^passwordauthentication'"
        )
        ssh.run(script, stream=True)


@cli.command("setup-key")
@click.option("--key-path", default=None, help="Where the .pem lives/gets written (default: devops/operationsdo/keys/<rc-stem>-prod.pem).")
@click.option("--regenerate", is_flag=True, help="Overwrite any existing key at the path with a fresh one.")
@click.pass_context
def cmd_setup_key(ctx, key_path, regenerate):
    """Generate + install an SSH deploy key on the droplet and wire it into the rc (guarded, idempotent).

    Creates a per-project 4096-bit RSA keypair if missing, appends the pubkey to the droplet's
    /root/.ssh/authorized_keys (over current auth), writes DROPLET_SSH_KEY_PATH + DROPLET_SSH_KEY_B64
    into the rc's target section, and verifies key-only login. Does NOT disable password auth — do that
    afterwards with `operationsdo droplet ssh-password off` once you've confirmed key login. --dry-run previews.
    """
    setup_key.run(ctx, key_path=key_path, regenerate=regenerate)


@cli.command("verify")
@click.argument("checks", nargs=-1)
@click.pass_context
def cmd_verify(ctx, checks):
    """Post-deploy health check against the configured droplet (reusable across projects).

    Runs all checks (ssh, containers, http, security), or only the ones you name:
    `operationsdo droplet verify ssh containers`. Reads HEALTHCHECK_URLS + [security] from the rc. Exits non-zero
    on failure, so it works as a CI/cron smoke test. --dry-run lists checks without connecting.
    """
    verify.run(ctx, list(checks))


@cli.command("scan")
@click.argument("checks", nargs=-1)
@click.option("--kill", is_flag=True, help="Quarantine: kill -9 flagged PIDs and stop their containers.")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.option("--forensics", is_flag=True, help="Capture evidence for flagged pids/containers first (→ /root/forensics-<label>.tgz, downloaded).")
@click.option("--forensics-dir", default=None, help="Local dir for the downloaded bundle (default ./forensics).")
@click.option("--label", default=None, help="Label for the forensics bundle (default UTC timestamp).")
@click.pass_context
def cmd_scan(ctx, checks, kill, as_json, forensics, forensics_dir, label):
    """Compromise / malware sweep of every container on the droplet.

    Checks: procs (deleted/tmp/random-named/impersonating binaries), conns (outbound to miner/C2
    ports or from flagged processes), nextjs (Next/React below the RSC-RCE safe floor), env
    (infra secrets inside web-facing containers). `operationsdo droplet scan procs conns` for a subset. Exits
    non-zero when anything is flagged; --kill also kills the PIDs + stops the containers.
    """
    scan.run(ctx, list(checks), kill=kill, as_json=as_json, forensics=forensics, forensics_dir=forensics_dir, label=label)


@cli.command("capacity")
@click.option("--json", "as_json", is_flag=True, help="Machine-readable output.")
@click.option("--watch", type=int, default=0, help="Re-poll every N seconds (Ctrl-C to stop).")
@click.pass_context
def cmd_capacity(ctx, as_json, watch):
    """Read-only load / RAM / disk snapshot of the droplet, with a HEADROOM/TIGHT/SATURATED verdict.

    Answers "can this droplet take more load right now?" before cranking a feed (serper-quality
    scoring, a crawl batch) or a deploy that raises throughput. Reports CPU cores vs load average,
    usable RAM, the top CPU consumers, and disk. Exits non-zero when SATURATED so it can gate a
    CI/cron step. `--watch N` re-polls so you can watch a crank live.
    """
    capacity.run(ctx, as_json=as_json, watch=watch)


@cli.command("reclaim")
@click.option("--list", "only_list", is_flag=True, help="Only list what would be removed.")
@click.pass_context
def cmd_reclaim(ctx, only_list):
    """Free the droplet's disk: remove old image versions. Nothing stops.

    Keeps every image a container uses and, per image, the newest other version (the release before). Volumes are
    not touched. `stack deploy --rollout` does the same before and after each release. On a shared host only this
    app's images are removed.
    """
    config = _require_config(ctx)
    validate(config, cleanup.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        if only_list:
            prefix = f"{config['REGISTRY_IMAGE'].strip().rstrip('/')}/" if config.get("REGISTRY_IMAGE") else ""
            code, out, _ = ssh.run(disk.list_cmd(prefix if tenancy.is_shared(ssh, config) else ""), stream=False)
            if code != 0:
                raise click.ClickException(f"Docker did not answer on the droplet (exit {code}).")
            click.echo(out.strip() or "Nothing to remove.")
        elif rollout.reclaim(ssh, config) is None and not ctx.obj["dry_run"]:
            raise click.ClickException("The disk was not cleaned.")


@cli.command("rotate-env")
@click.argument("key")
@click.argument("value", required=False)
@click.option("--generate", type=int, default=0, help="Generate a random urlsafe secret of N chars instead of VALUE.")
@click.option("--also", multiple=True, help="Extra keys that get the same value (e.g. the _CRAWLERAPP twin).")
@click.option("--upload/--no-upload", "upload", default=True, show_default=True, help="Push the rc to the GitLab File CI var (verified).")
@click.option("--deploy/--no-deploy", "do_deploy", default=True, show_default=True, help="Redeploy so containers get the new value.")
@click.option("--verify/--no-verify", "do_verify", default=True, show_default=True, help="Run `operationsdo droplet verify` after deploy.")
@click.pass_context
def cmd_rotate_env(ctx, key, value, generate, also, upload, do_deploy, do_verify):
    """Rotate one secret end-to-end: rc -> GitLab File CI var (verified) -> deploy -> verify.

    `operationsdo stack rotate-env NEXTAUTH_SECRET_CORE --generate 48`, or `operationsdo stack rotate-env EMAIL_SERVER_PASSWORD_CORE
    '<new>' --also EMAIL_SERVER_PASSWORD_CRAWLERAPP`. Backs the rc up first; never prints the value.
    """
    rotate_env.run(ctx, key, value, generate, also, upload, do_deploy, do_verify)


@cli.command("rotate-key")
@click.option("--keep-others", is_flag=True, help="Do NOT remove other authorized_keys entries.")
@click.option("--upload/--no-upload", "upload", default=True, show_default=True, help="Push the rc to the GitLab File CI var.")
@click.pass_context
def cmd_rotate_key(ctx, keep_others, upload):
    """Rotate the SSH deploy key: new keypair, install+verify, REVOKE old keys, push rc to CI."""
    rotate_key.run(ctx, keep_others=keep_others, upload=upload)


@cli.command("mask-vars")
@click.option("--group", "groups", multiple=True, help="Group path(s); default = every parent group of the project.")
@click.option("--project/--no-project", "include_project", default=True, show_default=True, help="Include project-level vars.")
@click.option("--protect", is_flag=True, help="ALSO set protected=true (breaks pipelines on unprotected branches!).")
@click.pass_context
def cmd_mask_vars(ctx, groups, include_project, protect):
    """Mask every maskable GitLab CI/CD variable in the project and its groups (values never printed)."""
    mask_vars.run(ctx, groups, include_project, protect)


@cli.command("block-ip")
@click.argument("ips", nargs=-1)
@click.option("--persist", is_flag=True, help="Also persist across reboots (a systemd unit on the droplet re-applies the list).")
@click.option("--unblock", is_flag=True, help="Remove the rules (and the list entry).")
@click.option("--list", "list_only", is_flag=True, help="Show current DROP rules only.")
@click.pass_context
def cmd_block_ip(ctx, ips, persist, unblock, list_only):
    """DROP attacker IPs in DOCKER-USER (container egress/ingress) + OUTPUT (host). Idempotent."""
    block_ip.run(ctx, ips, persist, unblock, list_only)


@cli.command("fleet")
@click.option("--dir", "directory", default="~/Programming", show_default=True, help="Root to discover *.operationsdorc under.")
@click.option("--checks", default="ssh,containers,nonroot,http,security,malware,nextjs,smtp", show_default=True, help="verify checks (comma).")
@click.option("--scan", "scan_checks", default="procs,conns,nextjs,env,host", show_default=True, help="scan checks (comma); empty to skip.")
@click.option("--only", multiple=True, help="Only rcs whose ROOT_DOMAIN contains this (repeatable).")
@click.option("--json", "as_json", is_flag=True)
@click.option("--local-only", is_flag=True, help="Skip the DigitalOcean inventory; use only rc files under --dir.")
@click.option("--map", "show_map", is_flag=True, help="No SSH: print droplet → rc → repo → app build contexts and exit.")
@click.pass_context
def cmd_fleet(ctx, directory, checks, scan_checks, only, as_json, local_only, show_map):
    """Whole-fleet health: DigitalOcean inventory (via operations.do) → verify + scan each active droplet
    using the matching rc's credentials; UNMANAGED droplets (no rc) are reported. Non-zero if anything needs attention."""
    fleet.run(ctx, directory, checks, scan_checks, only, as_json, local_only=local_only, show_map=show_map)


@cli.command("schedule-security")
@click.option("--cron", default="17 5 * * *", show_default=True, help="Cron (UTC).")
@click.option("--delete", is_flag=True)
@click.option("--list", "list_only", is_flag=True)
@click.pass_context
def cmd_schedule_security(ctx, cron, delete, list_only):
    """Create/update the daily GitLab schedule that runs security:* jobs with SECURITY_SCAN=1 (no deploy)."""
    schedule_security.run(ctx, cron, delete, list_only)


@cli.command("deploy")
@click.option("--registry", is_flag=True, help="Use pre-built registry images.")
@click.option(
    "--no-pull",
    is_flag=True,
    help="With --registry, do not pull images (use tags already loaded on the droplet).",
)
@click.option("--skip-preflight", is_flag=True, help="Skip preflight checks.")
@click.option(
    "--configure-dns",
    is_flag=True,
    help="During preflight, create missing Caddy A records (ROOT_DOMAIN, api.* → DROPLET_IP).",
)
@click.option(
    "--fix-wrong-dns",
    is_flag=True,
    help="With --configure-dns, replace A records pointing at the wrong IP.",
)
@click.option("--rollout", "rollout_mode", is_flag=True,
              help="Health-gated deploy with automatic rollback (skips `compose down`).")
@click.option("--tag", default=None,
              help="Image tag to deploy with --rollout (default: IMAGE_TAG from the rc, else 'latest').")
@click.option("--wait-timeout", default=rollout.DEFAULT_WAIT_TIMEOUT, show_default=True,
              help="Seconds to wait for containers to become healthy (--rollout).")
@click.pass_context
def cmd_deploy(ctx, registry, no_pull, skip_preflight, configure_dns, fix_wrong_dns,
               rollout_mode, tag, wait_timeout):
    """Full pipeline: cleanup -> sync -> upload-env -> [registry-login] -> restart.

    Runs the complete deployment sequence on the remote droplet. With
    --registry, pulls pre-built images from GitLab Container Registry
    instead of building on the droplet.

    With --rollout the sequence changes: cleanup is skipped (its `compose down`
    IS the outage a rollout exists to avoid, and it would destroy the containers
    a rollback falls back to), containers are recreated in place, and the release
    is gated on `compose up --wait` plus HEALTHCHECK_URLS. If either gate fails,
    the last known-good tag is redeployed automatically and the command still
    exits non-zero so CI sees a failed release.

    --rollout needs the compose file to reference `:${IMAGE_TAG:-latest}` and the
    services that matter to declare healthchecks. See `operationsdo stack release` / `operationsdo stack rollback`.
    """
    config = _require_config(ctx)
    validate(config, deploy.REQUIRED_KEYS)
    if registry and not no_pull and not gitlab_access.has_access(config):
        raise click.ClickException(
            "--registry needs GitLab access for the droplet's registry login: "
            "OPERATIONS_API_KEY + OPERATIONS_CLIENT_ID (a client bound to a GitLab connector), "
            "or a legacy GITLAB_TOKEN.")
    if not skip_preflight:
        with timing_phase("preflight_deploy", category="preflight"):
            run_preflight(
                config, DEPLOY_CHECKS,
                ssh_factory=lambda: _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]),
                registry=registry,
                **_preflight_kwargs(
                    ctx,
                    configure_dns=configure_dns,
                    fix_wrong_dns=fix_wrong_dns,
                ),
            )
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        with timing_phase("deploy_command_total", category="deploy"):
            deploy.run(
                ssh, config,
                registry_mode=registry,
                pull_images=not no_pull,
                rollout_mode=rollout_mode,
                tag=(tag or config.get("IMAGE_TAG") or "latest"),
                wait_timeout=wait_timeout,
            )


@cli.command("rollback")
@click.option("--to", default=None, help="Tag to restore (default: the recorded last-known-good).")
@click.option("--registry/--no-registry", default=True, show_default=True,
              help="Use the registry compose file.")
@click.option("--wait-timeout", default=rollout.DEFAULT_WAIT_TIMEOUT, show_default=True)
@click.pass_context
def cmd_rollback(ctx, to, registry, wait_timeout):
    """Restore a previous release.

    With no --to, restores whatever the last successful `deploy --rollout`
    recorded as known-good. Health is verified BEFORE the restored tag is
    recorded, so rolling back to something broken cannot quietly become the
    fallback for next time.
    """
    config = _require_config(ctx)
    validate(config, rollout.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        rollout.rollback(ssh, config, to=to, registry=registry, wait_timeout=wait_timeout)


@cli.command("release")
@click.pass_context
def cmd_release(ctx):
    """Show what is deployed now and what a rollback would restore."""
    config = _require_config(ctx)
    validate(config, rollout.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        last_good = rollout.read_last_good(ssh, config)
        running = rollout.running_image_tags(ssh, config)
    click.echo(f"last-known-good tag : {last_good or '(none recorded)'}")
    click.echo("running containers  :")
    for name, image in sorted(running.items()):
        click.echo(f"  {name:32s} {image}")


@cli.command("cleanup")
@click.pass_context
def cmd_cleanup(ctx):
    """Stop/remove Docker containers, images, prune (preserves caddy volumes).

    Removes all containers and images, prunes dangling resources and
    networks. Caddy data and config volumes are preserved so SSL
    certificates survive redeployments.
    """
    config = _require_config(ctx)
    validate(config, cleanup.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        cleanup.run(ssh, config)


@cli.command("sync")
@click.option("--registry", is_flag=True, help="Use registry compose file.")
@click.option("--keep-running", is_flag=True,
              help="Sync the repo ONLY — do not touch containers. Use this for a "
                   "config-file change (Caddyfile, compose) on a live stack.")
@click.option("--yes", is_flag=True, help="Skip the teardown confirmation.")
@click.pass_context
def cmd_sync(ctx, registry, keep_running, yes):
    """Git clone or fetch+reset on droplet.

    Clones the repository on first run, or fetches and hard-resets to the
    configured branch on subsequent runs, authenticating with the configured
    GitLab token.

    
    WARNING: by default this also TEARS THE STACK DOWN afterwards —
    `docker compose down` followed by `docker ps -aq | xargs docker rm -f`,
    which removes every container on the host, not just this app's.

    That is correct as a step inside `operationsdo stack deploy`, which brings the stack back
    up immediately afterwards. Run standalone it takes the site OFFLINE and
    leaves it there, which is a surprising way to lose production while pushing
    a one-line Caddyfile change.

    For a config-only sync on a live stack use --keep-running, then reload
    whatever consumes the file (e.g. `docker restart <app>_caddy`).
    """
    config = _require_config(ctx)
    validate(config, sync.REQUIRED_KEYS)

    if not keep_running and not yes and not ctx.obj["dry_run"]:
        click.echo(
            "This will sync the repo AND remove every container on the droplet "
            "(`compose down` + `docker rm -f`), leaving the site down until you "
            "start it again.\n"
            "  --keep-running   sync files only, stack stays up\n"
            "  operationsdo stack deploy       sync + bring the stack back up (what you usually want)"
        )
        click.confirm("Tear the stack down?", abort=True)

    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        sync.run(ssh, config, registry=registry, keep_running=keep_running)


@cli.command("upload-env")
@click.pass_context
def cmd_upload_env(ctx):
    """Flatten target config and SFTP upload as env file.

    Reads the .operationsdorc config, strips local-only keys (droplet
    credentials, GitLab token, etc.), and uploads the result as .env.do
    to the deploy path on the droplet.
    """
    config = _require_config(ctx)
    validate(config, upload_env.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        upload_env.run(ssh, config)


@cli.command("restart")
@click.option("--registry", is_flag=True, help="Use pre-built registry images.")
@click.pass_context
def cmd_restart(ctx, registry):
    """docker compose down + up (--build unless --registry).

    Stops all running containers and starts them again. Without
    --registry, rebuilds images locally on the droplet. With --registry,
    pulls pre-built images from GitLab Container Registry.
    """
    config = _require_config(ctx)
    validate(config, restart.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        restart.run(ssh, config, registry=registry)


@cli.command("start")
@click.option("--registry", is_flag=True, help="Use pre-built registry images.")
@click.pass_context
def cmd_start(ctx, registry):
    """docker compose up only.

    Starts containers without stopping them first. Useful for bringing
    services back up after a manual stop without triggering a full
    restart cycle.
    """
    config = _require_config(ctx)
    validate(config, start.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        start.run(ssh, config, registry=registry)


@cli.command("logs")
@click.argument("service", required=False)
@click.option("-n", "--tail", default=100, show_default=True, help="Number of lines to show.")
@click.option("-f", "--follow", "--attach", "follow", is_flag=True,
              help="Stream logs live (attach; Ctrl-C detaches, the container keeps running).")
@click.option(
    "--since",
    default=None,
    help="Only logs since duration (e.g. 10m, 1h, 2024-01-01T00:00:00).",
)
@click.option("--until", default=None, help="Only logs before this duration/timestamp.")
@click.option("-t", "--timestamps", is_flag=True, help="Prefix each line with its timestamp.")
@click.option("--container", default=None,
              help="Any running container instead of a compose service (unique substring ok).")
@click.option("-g", "--grep", "grep", default=None,
              help="Only lines matching this extended regex (case-insensitive), filtered on the droplet.")
@click.option("-C", "--context", default=0, show_default=True, help="Lines of context around --grep matches.")
@click.option("--raw", is_flag=True, help="Do NOT mask secrets (magic-link tokens, passwords, keys).")
@click.option(
    "--registry/--no-registry",
    default=None,
    help="Use COMPOSE_FILE_REGISTRY (default when set in .operationsdorc).",
)
@click.option(
    "--list",
    "list_services",
    is_flag=True,
    help="List compose services and running containers (no log output).",
)
@click.pass_context
def cmd_logs(ctx, service, tail, follow, since, until, timestamps, container, grep, context, raw,
             registry, list_services):
    """Tail, search or attach to container logs on the droplet — secrets masked by default.

    Examples:

    \b
      operationsdo droplet logs                                  # all services, last 100 lines
      operationsdo droplet logs core-backend -n 200              # one compose service, more history
      operationsdo droplet logs core-frontend -f                 # attach (follow live)
      operationsdo droplet logs --container frontend --since 1h  # any container, lenient name match
      operationsdo droplet logs core-frontend --since 2h -g "email sent|smtp|error" -C 2
      operationsdo droplet logs --since 30m -t                   # everything, timestamped
      operationsdo droplet logs --list                           # services + running containers
    """
    config = _require_config(ctx)
    validate(config, logs.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        logs.run(
            ssh,
            config,
            service=service,
            tail=tail,
            follow=follow,
            since=since,
            until=until,
            timestamps=timestamps,
            container=container,
            grep=grep,
            context=context,
            raw=raw,
            registry=registry,
            list_services=list_services,
            verbose=ctx.obj["verbose"],
        )


@cli.command("registry-login")
@click.pass_context
def cmd_registry_login(ctx):
    """docker login registry.gitlab.com on droplet.

    Authenticates the droplet's Docker daemon with GitLab Container
    Registry so it can pull pre-built images.
    """
    config = _require_config(ctx)
    validate(config, registry.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        registry.run(ssh, config)


@cli.command("certs")
@click.pass_context
def cmd_certs(ctx):
    """Inspect caddy cert directories.

    Lists the contents of Caddy's certificate storage directories
    to verify SSL certificates are provisioned.
    """
    config = _require_config(ctx)
    validate(config, certs.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        certs.run(ssh, config)


@cli.command("find-certs")
@click.pass_context
def cmd_find_certs(ctx):
    """Search for .pem/.crt/.key on droplet.

    Recursively searches the droplet filesystem for certificate files.
    Useful for debugging SSL issues when Caddy's cert directories
    are not in the expected location.
    """
    config = _require_config(ctx)
    validate(config, certs.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        certs.run_find(ssh, config)


@cli.command("exec", context_settings={"ignore_unknown_options": True})
@click.argument("container")
@click.argument("command", nargs=-1, required=True, type=click.UNPROCESSED)
@click.option("-w", "--workdir", default=None, help="Working directory inside the container.")
@click.option("-u", "--user", default=None, help="Run as this user.")
@click.option("-t", "--tty", "use_tty", is_flag=True, help="Allocate a TTY.")
@click.pass_context
def cmd_exec(ctx, container, command, workdir, user, use_tty):
    """Run a command inside a container on the droplet.

        operationsdo -c <rc> -t production exec backend -- alembic current
        operationsdo -c <rc> -t production exec backend -- python app/database/addtriggers.py

    `operationsdo droplet ssh` is interactive and takes no command, so operational one-liners had to be
    hand-rolled `ssh ... "docker exec ..."` with the host and key copied out of the rc.
    CONTAINER matches leniently: exact name, else the one running container containing it.
    """
    config = _require_config(ctx)
    validate(config, exec_in.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        exec_in.run(ssh, container, list(command), workdir=workdir,
                    interactive_tty=use_tty, user=user)


@cli.command("setup")
@click.pass_context
def cmd_setup(ctx):
    """Install Docker on fresh droplet.

    Runs the full Docker installation sequence: adds GPG key, configures
    apt repository, installs Docker Engine and Docker Compose plugin,
    and enables the Docker systemd service.
    """
    config = _require_config(ctx)
    validate(config, setup.REQUIRED_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        setup.run(ssh, config)


@cli.command("status")
@click.pass_context
def cmd_status(ctx):
    """Show running containers + disk usage.

    Displays docker ps, disk usage (df -h), and Docker system disk
    consumption on the remote droplet.
    """
    config = _require_config(ctx)
    validate(config, SSH_KEYS)
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        ssh.run("docker ps", stream=True)
        ssh.run("df -h", stream=True)
        ssh.run("docker system df", stream=True)


@cli.command("ping")
@click.pass_context
def cmd_ping(ctx):
    """Check if the droplet is reachable via SSH.

    Opens an SSH connection to the droplet and runs a trivial command.
    Exits 0 on success, 1 if the connection fails.
    """
    config = _require_config(ctx)
    validate(config, SSH_KEYS)
    host = config["DROPLET_IP"]
    if ctx.obj["dry_run"]:
        click.echo(f"[dry-run] SSH connect to {config['DROPLET_USER']}@{host}")
        return
    try:
        with _open_ssh(config, False, False) as ssh:
            output = ssh.run("echo ok", stream=False)
        click.echo(f"Connected to {host}")
    except Exception as e:
        click.echo(f"Cannot connect to {host}: {e}", err=True)
        raise SystemExit(1)


@cli.command("check-docker")
@click.pass_context
def cmd_check_docker(ctx):
    """Check if Docker and Docker Compose are installed on the droplet.

    SSHs into the droplet and runs docker --version and docker compose
    version. Prints the installed versions, or reports which component
    is missing. Exits 1 if either is not installed.
    """
    config = _require_config(ctx)
    validate(config, SSH_KEYS)
    host = config["DROPLET_IP"]
    if ctx.obj["dry_run"]:
        click.echo(f"[dry-run] Check Docker on {config['DROPLET_USER']}@{host}")
        return
    try:
        with _open_ssh(config, False, False) as ssh:
            rc_d, stdout_d, _ = ssh.run("docker --version", stream=False)
            rc_c, stdout_c, _ = ssh.run("docker compose version", stream=False)
        if rc_d == 0:
            click.echo(stdout_d.strip())
        else:
            click.echo("Docker is NOT installed", err=True)
        if rc_c == 0:
            click.echo(stdout_c.strip())
        else:
            click.echo("Docker Compose is NOT installed", err=True)
        if rc_d != 0 or rc_c != 0:
            raise SystemExit(1)
    except SystemExit:
        raise
    except Exception as e:
        click.echo(f"Cannot connect to {host}: {e}", err=True)
        raise SystemExit(1)


@cli.command("check-repo")
@click.pass_context
def cmd_check_repo(ctx):
    """Check if the GitLab repository is accessible.

    Runs git ls-remote against the configured GITLAB_REPO_URL using the
    GitLab token for authentication. Exits 0 if the repo is reachable,
    1 otherwise.
    """
    config = _require_config(ctx)
    repo_url = config.get("GITLAB_REPO_URL", "")
    if not repo_url:
        click.echo("GITLAB_REPO_URL not set", err=True)
        raise SystemExit(1)
    if ctx.obj["dry_run"]:
        click.echo(f"[dry-run] git ls-remote {repo_url}")
        return
    # The rc's GITLAB_TOKEN, or a short-lived read_repository deploy token from operations.do.
    cred = (gitlab_access.machine_credential(config, "check")
            if gitlab_access.has_access(config) else None)
    auth_url = gitlab_access.git_url(repo_url, cred)
    result = subprocess.run(
        ["git", "ls-remote", "--exit-code", auth_url, "HEAD"],
        capture_output=True, text=True, timeout=15,
    )
    if result.returncode == 0:
        click.echo(f"Repository reachable: {repo_url}")
    else:
        click.echo(f"Cannot reach repository: {repo_url}", err=True)
        if result.stderr:
            click.echo(result.stderr.strip(), err=True)
        raise SystemExit(1)


DEFAULT_REGISTRY = "registry.gitlab.com/pamfilico/operationsdo"


def _registry_prefix(config):
    """Derive the container registry path from GITLAB_REPO_URL.

    e.g. https://gitlab.com/pamfilico/panel.git -> registry.gitlab.com/pamfilico/panel
    """
    repo_url = config.get("GITLAB_REPO_URL", "")
    if not repo_url:
        return DEFAULT_REGISTRY
    # Strip scheme, .git suffix, and reconstruct as registry path
    path = repo_url.split("://", 1)[-1]  # gitlab.com/pamfilico/panel.git
    path = path.removesuffix(".git")  # gitlab.com/pamfilico/panel
    return f"registry.{path}"


def _parse_dockerfile_args(dockerfile_path):
    """Extract ARG names from a Dockerfile."""
    args = []
    try:
        with open(dockerfile_path) as f:
            for line in f:
                stripped = line.strip()
                if stripped.upper().startswith("ARG "):
                    # ARG NAME or ARG NAME=default
                    name = stripped[4:].split("=")[0].strip()
                    if name:
                        args.append(name)
    except FileNotFoundError:
        pass
    return args


def _load_service_build(ctx):
    """Load service→build mapping from [images] config section."""
    config_path = ctx.obj.get("config_path")
    target = ctx.obj.get("target", "production")
    path = find_config(config_path, target)
    images = load_images(path, target)
    if images is None:
        raise click.UsageError(
            "No [images] section found in .operationsdorc. "
            "Add an [images] section with service definitions, e.g.:\n\n"
            "  [images]\n"
            "  frontend = frontend/Dockerfile.prod : frontend\n"
            "  backend = backend/Dockerfile : backend\n"
            "  worker = backend/Dockerfile.worker : backend"
        )
    return images


def _build_config_with_git_version(config: dict) -> dict:
    """Overlay git short SHA as NEXT_PUBLIC_APP_VERSION to bust frontend build cache."""
    merged = dict(config)
    if merged.get("NEXT_PUBLIC_APP_VERSION"):
        return merged
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            cwd=Path.cwd(),
        )
        if result.returncode == 0 and result.stdout.strip():
            merged["NEXT_PUBLIC_APP_VERSION"] = result.stdout.strip()
    except OSError:
        pass
    return merged


@cli.command("build-push")
@click.option("--only", multiple=True, help="Build only specific services.")
@click.option("--no-push", is_flag=True, help="Build images locally but do not push to GitLab registry.")
@click.option("--no-cache", is_flag=True, help="Build without Docker layer cache.")
@click.option("--skip-preflight", is_flag=True, help="Skip preflight checks.")
@click.option(
    "--configure-dns",
    is_flag=True,
    help="During preflight, create missing Caddy A records (ROOT_DOMAIN, api.* → DROPLET_IP).",
)
@click.option(
    "--fix-wrong-dns",
    is_flag=True,
    help="With --configure-dns, replace A records pointing at the wrong IP.",
)
@click.pass_context
def cmd_build_push(ctx, only, no_push, no_cache, skip_preflight, configure_dns, fix_wrong_dns):
    """Build amd64 Docker images and push to GitLab Container Registry.

    Builds service images with --platform linux/amd64 for the DigitalOcean
    droplet, then pushes them to the GitLab Container Registry. Services
    are read from the [images] section in .operationsdorc. Use --only to
    build a subset.
    """
    config = _require_config(ctx)
    build_config = _build_config_with_git_version(config)
    dry_run = ctx.obj["dry_run"]
    service_build = _load_service_build(ctx)
    all_services = list(service_build.keys())

    if only:
        unknown = [s for s in only if s not in service_build]
        if unknown:
            raise click.UsageError(
                f"Unknown service(s): {', '.join(unknown)}. "
                f"Available: {', '.join(all_services)}"
            )

    if not skip_preflight:
        with timing_phase("preflight_build", category="preflight"):
            run_preflight(
                config, BUILD_CHECKS,
                **_preflight_kwargs(
                    ctx,
                    configure_dns=configure_dns,
                    fix_wrong_dns=fix_wrong_dns,
                ),
            )
    targets = list(only) if only else all_services
    reg = _registry_prefix(config)

    with timing_phase("build_push_total", category="build"):
        # Login to registry
        # The rc's GITLAB_TOKEN (+ GITLAB_REGISTRY_USER), or a 1-day write_registry
        # deploy token minted by operations.do — no personal token on the build host.
        registry_user = config.get("GITLAB_REGISTRY_USER", "")
        legacy = bool(config.get("GITLAB_TOKEN") and registry_user)
        if not no_push and (legacy or gitlab_access.has_access(config)):
            click.echo("Logging into GitLab Container Registry...")
            with timing_phase("registry_login_local", category="network"):
                if not dry_run:
                    cred = gitlab_access.machine_credential(config, "build")
                    subprocess.run(
                        ["docker", "login", "registry.gitlab.com",
                         "-u", cred.username or registry_user, "--password-stdin"],
                        input=cred.password, text=True, check=True, capture_output=True,
                    )

        for svc in targets:
            spec = service_build[svc]
            image = f"{reg}/{svc}:latest"
            cmd = [
                "docker", "build", "--platform", "linux/amd64",
                "-f", spec["dockerfile"],
            ]
            if no_cache:
                cmd.append("--no-cache")
            # Auto-detect ARGs from Dockerfile and pass matching config values
            dockerfile_args = _parse_dockerfile_args(spec["dockerfile"])
            for arg_name in dockerfile_args:
                value = build_config.get(arg_name, "")
                if value:
                    cmd += ["--build-arg", f"{arg_name}={value}"]
            cmd += ["-t", image, spec["context"]]

            click.echo(f"\nBuilding {svc} (local tag: {image})...")
            with timing_phase(f"docker_build_{svc}", category="build", service=svc):
                if dry_run:
                    click.echo(f"[dry-run] {' '.join(cmd)}")
                else:
                    subprocess.run(cmd, check=True)

            if no_push:
                click.echo("  (no registry push — image stays on this machine until transfer-images)")
            else:
                click.echo(f"Pushing {svc}...")
                with timing_phase(f"docker_push_{svc}", category="network", service=svc, image=image):
                    if dry_run:
                        click.echo(f"[dry-run] docker push {image}")
                    else:
                        subprocess.run(["docker", "push", image], check=True)

    action = "built" if no_push else "built and pushed"
    click.echo(f"\nDone. {action.capitalize()}: {', '.join(targets)}")


@cli.command("transfer-images")
@click.option("--only", multiple=True, help="Transfer only specific services.")
@click.option("--skip-preflight", is_flag=True, help="Skip preflight checks.")
@click.pass_context
def cmd_transfer_images(ctx, only, skip_preflight):
    """Upload locally built images to the droplet (skip GitLab registry).

    Run after ``operationsdo stack build-push --no-push``. Saves each image, SFTPs the
    archive to the droplet, and runs ``docker load``. Pair with
    ``operationsdo stack deploy --registry --no-pull``.
    """
    config = _require_config(ctx)
    validate(config, transfer_images.REQUIRED_KEYS)
    service_build = _load_service_build(ctx)
    if not skip_preflight:
        with timing_phase("preflight_transfer", category="preflight"):
            run_preflight(
                config, BUILD_CHECKS,
                **_preflight_kwargs(ctx),
            )
    with _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]) as ssh:
        transfer_images.run(
            ssh,
            config,
            service_build,
            only=only,
            dry_run=ctx.obj["dry_run"],
        )


@cli.command("ci-vars")
@click.pass_context
def cmd_ci_vars(ctx):
    """Push .operationsdorc vars to GitLab CI/CD project variables.

    Reads all variables from the merged config (DEFAULT + target section)
    and upserts them as GitLab CI/CD project variables via the REST API.
    Also creates a DOTENV_KEYS meta-variable listing the keys needed to
    reconstruct .env.do on the CI runner.
    """
    config = _require_config(ctx)
    validate(config, ci_vars.REQUIRED_KEYS)
    ci_vars.run(config, dry_run=ctx.obj["dry_run"])


@cli.command("upsert-var")
@click.option("--dir", "directory", default="devops/operationsdo", show_default=True,
              help="Directory scanned for *.operationsdorc files.")
@click.option("--protected/--no-protected", default=True, show_default=True,
              help="Mark the File variable protected (exposed to protected branches/tags only).")
@click.pass_context
def cmd_upsert_var(ctx, directory, protected):
    """Upload each devops/operationsdo/*.operationsdorc as a GitLab CI/CD FILE variable.

    Create-or-replace, one File variable per rc file, keyed by FILENAME uppercased
    (suite.operationsdorc -> SUITE_OPERATIONSDORC), in the project derived from each rc's
    GITLAB_REPO_URL, authenticating with that rc's own GITLAB_TOKEN. Lets CI later run e.g.
    `operationsdo -c "$SUITE_OPERATIONSDORC" -t production deploy --registry`.
    """
    upsert_var.run(directory, target=ctx.obj["target"],
                   protected=protected, dry_run=ctx.obj["dry_run"])


@cli.command("protect-branch")
@click.option("--branch", help="Branch to protect. Default: GITLAB_BRANCH from the rc, else main.")
@click.option("--check", is_flag=True,
              help="Report only and exit non-zero if unprotected; change nothing.")
@click.pass_context
def cmd_protect_branch(ctx, branch, check):
    """Protect the deploy branch so protected CI/CD variables actually resolve.

    `operationsdo gitlab upsert-var` uploads the rc as a PROTECTED File variable — right, since it
    holds the droplet password and SSH key. But GitLab exposes protected variables
    only to protected branches: if the deploy branch is not protected the variable
    expands to an empty string and the job fails with no useful message. Run this
    right after `upsert-var`, or with --check in a preflight.
    """
    config = ctx.obj["config"]
    if config is None:
        raise click.ClickException("No .operationsdorc found (use -c to point at one).")
    protect_branch.run(config, branch=branch, check=check, dry_run=ctx.obj["dry_run"])


@cli.command("compare-var")
@click.option("--dir", "directory", default="devops/operationsdo", show_default=True,
              help="Directory scanned for *.operationsdorc files.")
@click.pass_context
def cmd_compare_var(ctx, directory):
    """Compare each upserted *.operationsdorc against its GitLab File variable (drift check).

    For each rc file, the operations.do backend fetches the GitLab File variable (SUITE_OPERATIONSDORC, ...)
    and diffs it against the local file. Prints in-sync / drift per file and exits 1 if any drift.
    """
    drift = compare_var.run(directory, target=ctx.obj["target"])
    if drift:
        ctx.exit(1)


@cli.command("ssh")
@click.pass_context
def cmd_ssh(ctx):
    """Open interactive SSH session.

    Spawns an interactive ssh process to the droplet. Uses the system
    ssh binary so that terminal features (PTY, colors, etc.) work
    as expected.
    """
    config = _require_config(ctx)
    validate(config, SSH_KEYS)
    if ctx.obj["dry_run"]:
        click.echo(f"[dry-run] ssh {config['DROPLET_USER']}@{config['DROPLET_IP']}")
        return
    subprocess.run(["ssh", f"{config['DROPLET_USER']}@{config['DROPLET_IP']}"])


@cli.command("preflight")
@click.option("--build", "mode", flag_value="build", help="Run build-push checks only.")
@click.option("--deploy", "mode", flag_value="deploy", help="Run deploy checks only.")
@click.option(
    "--configure-dns",
    is_flag=True,
    help="Fetch DNS from operations.do; create missing Caddy A records for DROPLET_IP.",
)
@click.option(
    "--fix-wrong-dns",
    is_flag=True,
    help="With --configure-dns, replace A records pointing at the wrong IP.",
)
@click.pass_context
def cmd_preflight(ctx, mode, configure_dns, fix_wrong_dns):
    """Run preflight checks without executing any commands.

    By default runs all checks. Use --build or --deploy to run only
    the checks relevant to that command. Useful for CI pipelines and
    manual verification before deployment.
    """
    config = _require_config(ctx)
    if mode == "build":
        checks = BUILD_CHECKS
    elif mode == "deploy":
        checks = DEPLOY_CHECKS
    else:
        checks = ALL_CHECKS
    run_preflight(
        config, checks,
        ssh_factory=lambda: _open_ssh(config, ctx.obj["dry_run"], ctx.obj["verbose"]),
        **_preflight_kwargs(
            ctx,
            configure_dns=configure_dns,
            fix_wrong_dns=fix_wrong_dns,
        ),
    )


@cli.command("describe")
@click.option("--key", "-k", default=None, help="Show only a specific description key.")
@click.pass_context
def cmd_describe(ctx, key):
    """Show the deployment architecture description.

    Reads the [deployment_description] section from .operationsdorc and
    prints a human-readable summary of the deployment topology. Use --key
    to show a specific component (e.g. --key frontend).
    """
    config_path = ctx.obj.get("config_path")
    target = ctx.obj.get("target", "production")
    path = find_config(config_path, target)
    desc = load_deployment_description(path)
    if desc is None:
        click.echo("No [deployment_description] section found in .operationsdorc.")
        raise SystemExit(1)

    if key:
        value = desc.get(key)
        if value is None:
            click.echo(f"Unknown key: {key}. Available: {', '.join(desc.keys())}", err=True)
            raise SystemExit(1)
        click.echo(f"{key}: {value}")
    else:
        for k, v in desc.items():
            click.echo(f"\n{click.style(k, bold=True)}")
            click.echo(f"  {v}")
        click.echo()


@cli.command("init")
@click.option("--gitlab-token", envvar="GITLAB_TOKEN", required=True, help="GitLab personal access token.")
@click.pass_context
def cmd_init(ctx, gitlab_token):
    """Download CI/CD variables from GitLab and create .operationsdorc.

    Fetches all project CI/CD variables from GitLab, separates them into
    local-only (DEFAULT section) and deployment (production section) keys,
    and writes the config file. Use when setting up a new development
    machine or when .operationsdorc is missing.
    """
    init_config.download(gitlab_token, dry_run=ctx.obj["dry_run"])


# --------------------------------------------------------------------------- #
# runner — moved under `operationsdo gitlab runner` (operations.commands.gitlab_runner);
# `operationsdo runner …` stays as a hidden alias for one release.
# --------------------------------------------------------------------------- #
cli.add_command(runner_alias)


# --------------------------------------------------------------------------- #
# Noun-first namespaces (droplet / stack / gitlab / rc / api). MUST stay last:
# it moves commands registered above and keeps their old flat names as aliases.
# --------------------------------------------------------------------------- #
from operations.namespaces import install as _install_namespaces  # noqa: E402

_install_namespaces(cli)
