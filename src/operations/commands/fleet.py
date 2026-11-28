"""`operationsdo fleet` — verify + scan EVERY droplet DigitalOcean knows about (the whole fleet, one table).

WHY THIS EXISTS (2026-08-16 ads.example incident, "health check all cloud services")
--------------------------------------------------------------------------------
The botnet that owned ads.example was not targeting us — it was scanning the Internet for one
Next.js CVE. Every other droplet we run the same stack on (operations.do, adminfa.st, budgetfa.st,
invoice.example, project.example, the rent.example inbox…) was therefore equally at risk, and the honest
answer to "are we OK?" required running `operationsdo droplet verify` and `operationsdo droplet scan` against each of them, one rc
at a time, and reading six outputs. This command discovers every `*.operationsdorc` under a
directory (skipping `*.example`, `*.bak*`, and rcs with no/placeholder `DROPLET_IP`), runs the
checks against each droplet, and prints one table. Non-zero exit if any droplet fails/flags —
so it can be a cron/CI job for the whole fleet.

The fleet run on 2026-08-16 found: no malware anywhere, every Next ≥ the RSC-RCE floor, but
5/6 frontends carrying `DROPLET_SSH_KEY_B64` + `SQLALCHEMY_DATABASE_URI` via `env_file:` — the
exact blast-radius mistake that turned ads.example's RCE into an SMTP-credential theft. That is
what the `env` column below is for.

INVENTORY comes from DigitalOcean (through the operations.do API — `OPERATIONS_API_URL/_KEY` in the
rc you pass with -c, same as `operationsdo api droplets list`), NOT from whatever rc files happen to be on
this laptop: every droplet DO knows about is a row. Local rcs are only used to find the SSH
credentials for each droplet (matched by public IP). A droplet with no matching rc is reported
as UNMANAGED (we can't check it — and that itself is a finding); `off` droplets are listed but
skipped. `--local-only` falls back to the pure rc discovery when operations.do is unreachable.

    operationsdo -c <any rc with OPERATIONS_API_*> fleet   # DO inventory → verify + scan each active droplet
    operationsdo fleet --dir /path --checks ssh,containers,malware,nextjs --scan procs,conns,nextjs,env
    operationsdo fleet --only ads.example --only operations.do     # filter by ROOT_DOMAIN substring
    operationsdo fleet --dry-run                          # list what would run
    operationsdo fleet --json
    operationsdo fleet --map          # NO SSH: print droplet → rc → repo → app build-contexts (the [images]
                             #   section / compose build contexts), i.e. exactly which directories
                             #   ship to that droplet. Use this BEFORE auditing/patching repos so you
                             #   don't touch code that isn't deployed (e.g. project.example lives in the
                             #   `workspace/` monorepo next to `software`, which is NOT deployed).

Each droplet is contacted with its own rc's credentials (key preferred, password fallback).
Failures to connect are reported as a row, never abort the fleet.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import click

from operations.api_client import OpsApiClient
from operations.commands import scan as _scan
from operations.commands import verify as _verify
from operations.config import load_config
from operations.ssh import SSHConnection, load_private_key

SKIP_IPS = {"", "CHANGE_ME", "0.0.0.0", "127.0.0.1"}


def discover(root: Path) -> list[Path]:
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in ("node_modules", ".git", ".venv", "venv", "__pycache__", "temp", "_archive")]
        for fn in filenames:
            if fn.endswith(".operationsdorc") and not fn.endswith(".example") and ".bak" not in fn:
                out.append(Path(dirpath) / fn)
    return sorted(out)


def _load(rc: Path, target: str) -> dict | None:
    try:
        cfg = load_config(rc, target)
    except Exception:  # noqa: BLE001 — a broken rc must not stop the fleet
        return None
    if cfg.get("DROPLET_IP", "").strip() in SKIP_IPS:
        return None
    return cfg


def check_one(cfg: dict, rc: Path, verify_checks: list[str], scan_checks: list[str], verbose: bool) -> dict:
    row = {"domain": cfg.get("ROOT_DOMAIN", "?"), "ip": cfg.get("DROPLET_IP"), "rc": str(rc),
           "verify": {}, "scan": None, "error": None}
    try:
        with SSHConnection(host=cfg["DROPLET_IP"], user=cfg.get("DROPLET_USER", "root"),
                           password=cfg.get("DROPLET_PASSWORD", ""), pkey=load_private_key(cfg),
                           verbose=verbose) as conn:
            for name in verify_checks:
                r = _verify.CHECKS[name](cfg, conn, rc)
                row["verify"][name] = "skip" if r.skipped else ("ok" if r.passed else f"FAIL: {r.message}")
            if scan_checks:
                res = _scan.analyze(_scan.collect(conn, scan_checks), scan_checks)
                row["scan"] = {
                    "procs": len(res.get("procs", [])), "conns": len(res.get("conns", [])),
                    "nextjs_vuln": sum(1 for x in res.get("nextjs", []) if x["vulnerable"]),
                    "nextjs": [f"{x['container']}={x['next']}" for x in res.get("nextjs", [])],
                    "env": [f"{x['container']}: {', '.join(x['dangerous'])}" for x in res.get("env", [])],
                    "host": [f"{x['kind']}: {x.get('exe') or x.get('path') or x.get('entry') or x.get('peer') or x['reason']}" for x in res.get("host", [])],
                    "flagged": _scan.flagged_count(res),
                }
    except Exception as e:  # noqa: BLE001
        row["error"] = str(e)[:160]
    return row


def do_inventory(config: dict) -> list[dict]:
    """[{id,name,status,ip}] from DigitalOcean via operations.do. Raises on any failure."""
    api_key, api_url = config.get("OPERATIONS_API_KEY", ""), config.get("OPERATIONS_API_URL", "")
    if not api_key or not api_url:
        raise click.UsageError("OPERATIONS_API_KEY / OPERATIONS_API_URL missing in the rc (needed for the DO inventory; or use --local-only)")
    data = OpsApiClient(api_url, api_key).sdk.droplets.list()
    if not isinstance(data, list):
        raise click.ClickException(f"unexpected droplets payload: {str(data)[:120]}")
    out = []
    for d in data:
        v4 = (d.get("networks") or {}).get("v4") or []
        pub = next((n.get("ip_address") for n in v4 if n.get("type") == "public"), None)
        out.append({"id": d.get("id"), "name": d.get("name"), "status": d.get("status"), "ip": pub})
    return out


def app_dirs(rc: Path, target: str) -> list[str]:
    """Directories that actually ship to this droplet: the rc's [images] entries
    (`name = Dockerfile : context`), falling back to build contexts in COMPOSE_FILE."""
    import configparser, re as _re
    out = []
    try:
        cp = configparser.ConfigParser(interpolation=None, strict=False)
        cp.read(rc)
        if cp.has_section("images"):
            defaults = set(cp.defaults())
            for k, v in cp.items("images"):
                if k in defaults:
                    continue                      # configparser leaks [DEFAULT] keys into every section
                m = _re.match(r"\s*(\S*Dockerfile\S*)\s*:\s*(\S+)", v)
                if m:
                    out.append(f"{k}: {m.group(1)}  (ctx {m.group(2)})")
    except Exception:  # noqa: BLE001
        pass
    if not out:
        cfg = _load(rc, target) or {}
        comp = cfg.get("COMPOSE_FILE")
        root = rc.parent
        if "devops/operationsdo" in str(rc):
            root = rc.parent.parent.parent
        f = root / comp if comp else None
        if f and f.exists():
            for ln in f.read_text().splitlines():
                m = _re.match(r"\s+context:\s*(\S+)", ln)
                if m:
                    out.append(f"build ctx {m.group(1)}")
    return out


def run(ctx, directory: str, verify_checks: str, scan_checks: str, only: tuple[str, ...], as_json: bool,
        local_only: bool = False, show_map: bool = False) -> None:
    root = Path(directory).expanduser()
    target = ctx.obj.get("target", "production")
    vchecks = [c for c in verify_checks.split(",") if c]
    schecks = [c for c in scan_checks.split(",") if c]
    bad = [c for c in vchecks if c not in _verify.CHECKS] + [c for c in schecks if c not in _scan.CHECKS]
    if bad:
        raise click.UsageError(f"unknown check(s): {', '.join(bad)}")
    rcs = discover(root)
    by_ip: dict[str, tuple[Path, dict]] = {}
    for rc in rcs:
        cfg = _load(rc, target)
        if cfg is not None:
            by_ip.setdefault(cfg["DROPLET_IP"].strip(), (rc, cfg))

    unmanaged, off = [], []
    if local_only:
        targets = list(by_ip.values())
        source = f"{len(rcs)} rc file(s) under {root} (--local-only)"
    else:
        inv = do_inventory(ctx.obj.get("config") or {})
        targets = []
        for d in inv:
            if d["status"] != "active":
                off.append(d)
                continue
            hit = by_ip.get(d["ip"] or "")
            if hit:
                targets.append(hit)
            else:
                unmanaged.append(d)
        source = f"DigitalOcean inventory: {len(inv)} droplet(s), {len(off)} off, {len(unmanaged)} without a local rc"
    if only:
        targets = [(rc, cfg) for rc, cfg in targets if any(o in cfg.get("ROOT_DOMAIN", "") for o in only)]
    if not as_json:
        click.echo(f"fleet: {source} → checking {len(targets)}")
        for d in off:
            click.echo(f"  ⊘ {d['name']:<22} {str(d['ip']):<16} {d['status']} (skipped)")
        for d in unmanaged:
            click.echo(f"  ⚠ {d['name']:<22} {str(d['ip']):<16} active but NO rc found under {root} — UNMANAGED, not checked")
    if show_map:
        for rc, cfg in targets:
            repo = rc.parent.parent.parent if "devops/operationsdo" in str(rc) else rc.parent
            click.echo(f"  {cfg.get('ROOT_DOMAIN','?'):<20} {cfg.get('DROPLET_IP'):<16} repo={repo}")
            click.echo(f"      rc: {rc}")
            for a in app_dirs(rc, target):
                click.echo(f"      ships: {a}")
        return
    if ctx.obj["dry_run"]:
        for rc, cfg in targets:
            click.echo(f"  [dry-run] {cfg.get('ROOT_DOMAIN','?'):<20} {cfg.get('DROPLET_IP'):<16} {rc}")
        return
    rows = [check_one(cfg, rc, vchecks, schecks, ctx.obj["verbose"]) for rc, cfg in targets]
    for d in unmanaged:
        rows.append({"domain": d["name"], "ip": d["ip"], "rc": None, "verify": {}, "scan": None,
                     "error": "UNMANAGED: no rc for this active droplet"})
    if as_json:
        click.echo(json.dumps(rows, indent=2))
    else:
        for r in rows:
            head = f"  {r['domain']:<20} {str(r['ip']):<16}"
            if r["error"]:
                click.echo(f"{head} ✗ ERROR {r['error']}")
                continue
            fails = [f"{k}: {v}" for k, v in r["verify"].items() if v.startswith("FAIL")]
            sc = r["scan"] or {}
            mark = "✗" if fails or sc.get("flagged") else "✓"
            click.echo(f"{head} {mark} verify {len([v for v in r['verify'].values() if v=='ok'])}/{len(r['verify'])} ok"
                       + (f" | malware procs={sc.get('procs')} conns={sc.get('conns')} nextjs_vuln={sc.get('nextjs_vuln')} env={len(sc.get('env', []))} host={len(sc.get('host', []))}" if sc else ""))
            for f in fails:
                click.echo(f"      ✗ {f}")
            for e in sc.get("env", []):
                click.echo(f"      ⚠ env {e}")
            for h in sc.get("host", []):
                click.echo(f"      ⚠ host {h}")
            if sc.get("nextjs"):
                click.echo(f"      next: {', '.join(sc['nextjs'])}")
    problems = sum(1 for r in rows if r["error"] or any(v.startswith("FAIL") for v in r["verify"].values()) or (r["scan"] or {}).get("flagged"))
    if problems:
        raise click.ClickException(f"fleet: {problems}/{len(rows)} droplet(s) need attention")
    if not as_json:
        click.echo("fleet: all clean.")
