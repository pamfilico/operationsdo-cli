"""`operationsdo do databases pool-audit` — is anything on this droplet still bypassing the connection pool?

Repointing an app at a pooler is an environment change, so it only takes effect on containers
that were RECREATED. Restarting the two obvious services is not the same as restarting the stack:
on adsapp, 15 containers — every cron, every worker — stayed on the old direct URI with the
previous credentials, while the two that had been restarted looked perfectly healthy. Server-side
connection counts barely moved and the cutover was nearly reported as done.

So this asks every running container what it is actually pointed at, rather than trusting the rc.
"""

from __future__ import annotations

import click

from operations.ssh import SSHConnection, load_private_key

#: One round-trip. For every container, print its name and the DB URI's host:port/database with
#: the credentials stripped — the password must not travel back over this channel or land in a
#: terminal scrollback.
PROBE = r"""
for c in $(docker ps --format '{{.Names}}'); do
  u=$(docker exec "$c" env 2>/dev/null | grep -m1 -E '^SQLALCHEMY_DATABASE_URI=' | cut -d= -f2-)
  [ -z "$u" ] && continue
  echo "$c $(echo "$u" | sed -E 's#^[a-z+]+://[^@]*@##' | sed -E 's#\?.*##')"
done
"""


def _classify(target: str, pooled_port: str) -> str:
    return "pooled" if f":{pooled_port}/" in target else "DIRECT"


@click.command("pool-audit")
@click.option("--pooled-port", default="25061", show_default=True,
              help="Port the connection pooler listens on.")
@click.option("--json", "as_json", is_flag=True, help="Emit the parsed rows.")
@click.pass_context
def pool_audit(ctx, pooled_port, as_json):
    """Show which containers use the pool and which still connect directly.

        operationsdo -c <rc> -t production db pool-audit

    Exits non-zero if anything is still direct, so it can gate a deploy.
    """
    import json as _json

    config = ctx.obj.get("config")
    if not config or not config.get("DROPLET_IP"):
        raise click.UsageError("Config with DROPLET_IP required (pass -c <rc>).")
    if ctx.obj.get("dry_run"):
        click.echo(f"[dry-run] would read container env on {config['DROPLET_IP']} (read-only)")
        return

    with SSHConnection(
        host=config["DROPLET_IP"], user=config.get("DROPLET_USER", "root"),
        password=config.get("DROPLET_PASSWORD", ""), pkey=load_private_key(config),
        verbose=ctx.obj.get("verbose", False),
    ) as ssh:
        _, out, _ = ssh.run(PROBE, stream=False)

    rows = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) == 2 and "/" in parts[1]:
            rows.append({"container": parts[0], "target": parts[1],
                         "mode": _classify(parts[1], pooled_port)})

    if as_json:
        click.echo(_json.dumps(rows, indent=2))
    else:
        if not rows:
            click.echo("No container exposes SQLALCHEMY_DATABASE_URI.")
            return
        click.echo(f"  {'CONTAINER':42s} {'MODE':8s} TARGET")
        for row in sorted(rows, key=lambda r: (r["mode"] == "pooled", r["container"])):
            click.echo(f"  {row['container']:42s} {row['mode']:8s} {row['target']}")

    direct = [r for r in rows if r["mode"] == "DIRECT"]
    if direct:
        click.echo(f"\n  {len(direct)} container(s) still connect DIRECTLY. Recreate them — an "
                   f"environment\n  change only reaches a container that was recreated, not "
                   f"merely restarted.")
        ctx.exit(1)
    click.echo(f"\n  All {len(rows)} container(s) go through the pool.")
