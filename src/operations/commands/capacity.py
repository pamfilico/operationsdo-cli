"""`operationsdo droplet capacity` — read-only load / RAM / disk snapshot of the droplet, with a verdict.

WHY THIS EXISTS
---------------
Before cranking a feed (serper-quality scoring, a crawl batch, an import) you need the honest answer
to "can this droplet take more load *right now*?" — not a guess. This SSHes the configured droplet
and reports CPU cores vs load average, usable RAM, the top CPU/RAM consumers, and disk, then prints a
HEADROOM / TIGHT / SATURATED verdict. It is strictly read-only (no docker/systemctl/state changes) and
exits non-zero when SATURATED, so it can gate a CI/cron step or a deploy that raises throughput.

    operationsdo -c <rc> capacity              # one-shot snapshot + verdict
    operationsdo -c <rc> capacity --json       # machine-readable
    operationsdo -c <rc> capacity --watch 5    # re-poll every 5s (Ctrl-C to stop) — watch a crank live

Contacts the droplet with the rc's own credentials (key preferred, password fallback), same as
`operationsdo droplet verify` / `operationsdo droplet scan`.
"""

from __future__ import annotations

import json
import time

import click

from operations.ssh import SSHConnection, load_private_key

# One round-trip: a META line (cores, 3 load figures, mem total/used/avail MB, disk) + top consumers.
PROBE = r"""
CORES=$(nproc)
read L1 L5 L15 _ < /proc/loadavg
MEM=$(free -m | awk '/^Mem:/{print $2" "$3" "$7}')      # total used available (MB)
DISK=$(df -h / | awk 'NR==2{print $3"/"$2" ("$5")"}')
echo "META $CORES $L1 $L5 $L15 $MEM|$DISK"
docker stats --no-stream --format '{{.Name}} {{.CPUPerc}} {{.MemUsage}}' 2>/dev/null | sort -t' ' -k2 -rn | head -6
"""

_MARK = {"HEADROOM": "✓", "TIGHT": "▲", "SATURATED": "✗"}


def verdict(cores: int, load1: float, avail_mb: int) -> tuple[str, str]:
    """Load-per-core + usable RAM → (level, reason). load/core ≈ 1.0 means the CPU is pinned."""
    per = (load1 / cores) if cores else load1
    if per < 0.7 and avail_mb > 1500:
        return "HEADROOM", f"can take more load (load/core {per:.2f}, {avail_mb}MB free)"
    if per < 1.0 and avail_mb > 700:
        return "TIGHT", f"modest bursts only (load/core {per:.2f}, {avail_mb}MB free)"
    return (
        "SATURATED",
        f"do NOT add sustained load — burst from local against the prod DB, or resize "
        f"(load/core {per:.2f}, {avail_mb}MB free)",
    )


def probe(conn: SSHConnection) -> dict:
    _, out, _ = conn.run(PROBE, stream=False)
    meta, tops = None, []
    for ln in out.splitlines():
        if ln.startswith("META "):
            meta = ln[5:]
        elif ln.strip():
            tops.append(ln.strip())
    if not meta:
        raise click.ClickException(f"unexpected probe output: {out[:160]!r}")
    left, _, disk = meta.partition("|")
    p = left.split()
    cores = int(p[0])
    l1, l5, l15 = float(p[1]), float(p[2]), float(p[3])
    total, used, avail = int(p[4]), int(p[5]), int(p[6])
    level, why = verdict(cores, l1, avail)
    return {
        "cores": cores, "load": [l1, l5, l15],
        "mem_total_mb": total, "mem_used_mb": used, "mem_avail_mb": avail,
        "disk": disk, "top": tops, "verdict": level, "verdict_reason": why,
    }


def _emit(r: dict) -> None:
    click.echo(
        f"load: {r['load'][0]} {r['load'][1]} {r['load'][2]}  ({r['cores']} vCPU) | "
        f"RAM avail: {r['mem_avail_mb']}MB/{r['mem_total_mb']}MB | disk: {r['disk']}"
    )
    for t in r["top"]:
        click.echo(f"  {t}")
    click.echo(f"{_MARK.get(r['verdict'], '?')} VERDICT: {r['verdict']} — {r['verdict_reason']}")


def run(ctx, as_json: bool = False, watch: int = 0) -> None:
    config = ctx.obj.get("config")
    if not config or not config.get("DROPLET_IP"):
        raise click.UsageError("Config with DROPLET_IP required (pass -c <rc>).")

    def once() -> dict:
        with SSHConnection(
            host=config["DROPLET_IP"], user=config.get("DROPLET_USER", "root"),
            password=config.get("DROPLET_PASSWORD", ""), pkey=load_private_key(config),
            verbose=ctx.obj.get("verbose", False),
        ) as ssh:
            return probe(ssh)

    if ctx.obj.get("dry_run"):
        click.echo(f"[dry-run] would probe {config['DROPLET_IP']} (read-only load/mem/disk)")
        return

    if watch and not as_json:
        try:
            while True:
                click.echo(time.strftime("%H:%M:%S"))
                _emit(once())
                click.echo()
                time.sleep(watch)
        except KeyboardInterrupt:
            return

    r = once()
    click.echo(json.dumps(r, indent=2)) if as_json else _emit(r)
    if r["verdict"] == "SATURATED":
        raise click.ClickException("droplet SATURATED — do not add sustained load")
