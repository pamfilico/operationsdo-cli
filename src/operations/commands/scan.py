"""`operationsdo droplet scan` — compromise / malware sweep of the droplet's containers.

Born from the 2026-08-16 ads.example incident: two Next.js 16.0.0 containers were exploited via
the RSC deserialization RCE (CVE-2025-55182 family) and ran a cryptominer + backdoor as the
container user (binaries dropped in /tmp, deleted after exec, random 8-char names, one
masquerading as `redis-server`), beaconing to a C2 on a non-standard port. Nothing in the normal
`verify` checks would have caught it: containers were "healthy", non-root, SSH was key-only.

Checks (each is host-side over SSH, read-only unless --kill):

    procs   — every process inside every container: flag exe that is (deleted), lives in
              /tmp, /dev/shm, /var/tmp, /run, has a random-looking name, or impersonates a
              well-known daemon (redis-server, kworker, sshd…) inside a container whose image
              is not that daemon
    conns   — established outbound TCP connections from container processes; flag those owned
              by a suspicious process (see procs) or going to classic mining/C2 ports
    nextjs  — every container that ships node_modules/next: compare next + react versions to
              the RSC-RCE safe floor (Next ≥ 15.0.5/15.1.9/15.2.6/15.3.6/15.4.8/15.5.7/16.0.7;
              React ≥ 19.0.1/19.1.2/19.2.1)
    env     — web-facing containers (next-server / node, or name matching frontend|nextjs)
              must not carry infra secrets (DROPLET_SSH_KEY_B64, DROPLET_PASSWORD, GITLAB_TOKEN,
              SQLALCHEMY_DATABASE_URI*, *_SECRET_KEY_* of another app, …)
    host    — the droplet ITSELF (outside containers): processes whose exe is deleted or under
              /tmp,/dev/shm,/var/tmp (ignoring the benign package-upgrade leftovers systemd-logind /
              agetty / unattended-upgrades), executables in /tmp-like dirs, root crontab entries,
              systemd units changed in the last 30 days, established connections to miner/C2 ports,
              and sshd still accepting passwords / root passwords. Added after the 2026-08-16 fleet
              sweep found 5 droplets with `PasswordAuthentication yes` and 1k–7k brute-force
              attempts a day — `verify security` only checked fail2ban/ufw/perms.

    operationsdo -c <rc> -t production scan              # all checks, report only
    operationsdo -c <rc> -t production scan procs conns  # subset
    operationsdo -c <rc> -t production scan --kill       # ALSO kill -9 flagged PIDs + stop their containers
    operationsdo -c <rc> -t production scan --forensics  # BEFORE anything else, capture evidence for flagged
                                                #   pids: /proc/<pid>/{exe,environ,maps,status,fd},
                                                #   docker top/diff/logs, ss inside the netns →
                                                #   /root/forensics-<label>.tgz (downloaded to
                                                #   ./forensics/ unless --forensics-dir). Combine
                                                #   with --kill for capture-then-quarantine.
    operationsdo -c <rc> -t production scan --json       # machine-readable

Exit code is non-zero when anything is flagged, so it doubles as a cron/CI tripwire.
`operationsdo droplet verify` also runs `malware` (= procs+conns) and `nextjs` so a routine health check fails
loudly if the box is owned again.
"""

from __future__ import annotations

import json
import re

import click

from operations import tenancy

from operations.config import validate
from operations.ssh import SSHConnection, load_private_key

# ── heuristics ─────────────────────────────────────────────────────────────────────────────────

SUSPICIOUS_EXE_DIRS = ("/tmp/", "/dev/shm/", "/var/tmp/", "/run/", "/proc/")
# processes that legitimately live in / run from these paths (none in a sane app container)

# daemon names malware likes to impersonate. Allowed only when the container's image looks like
# that daemon (substring match on the image name).
IMPERSONATED = {
    "redis-server": "redis",
    "kworker": None,       # kernel threads never appear inside a container process list
    "kworkerd": None,
    "kthreadd": None,
    "sshd": "ssh",
    "crond": "cron",
    "nginx": "nginx",
    "postgres": "postgres",
    "mysqld": "mysql",
    "kdevtmpfsi": None,
    "kinsing": None,
    "xmrig": None,
    "minerd": None,
}

# CamelCase / mixed 6-10 char names with no vowel structure, e.g. XXjDoPFI, XXKIlKMa, XXpbbfcA
RANDOM_NAME_RE = re.compile(r"^[A-Za-z]{6,10}$")

# ports historically used by miners / C2 (very small, high-signal list — not a firewall)
MINING_C2_PORTS = {3333, 4444, 5555, 7777, 8888, 9999, 14444, 33333, 45560, 45700, 1337, 31337, 6666, 6667}

# Next.js / React RSC RCE (React2Shell, CVE-2025-55182 / CVE-2025-66478) safe floors, per minor.
NEXT_SAFE = {
    (15, 0): (15, 0, 5),
    (15, 1): (15, 1, 9),
    (15, 2): (15, 2, 6),
    (15, 3): (15, 3, 6),
    (15, 4): (15, 4, 8),
    (15, 5): (15, 5, 7),
    (16, 0): (16, 0, 7),
}
REACT_SAFE = {
    (19, 0): (19, 0, 1),
    (19, 1): (19, 1, 2),
    (19, 2): (19, 2, 1),
}

# infra / cross-app secrets that must never sit in a web-facing container
DANGEROUS_ENV_RE = re.compile(
    r"^(DROPLET_SSH_KEY_B64|DROPLET_SSH_KEY_PATH|DROPLET_PASSWORD|GITLAB_TOKEN|OPERATIONS_API_KEY|"
    r"SQLALCHEMY_DATABASE_URI(_[A-Z]+)?|DATABASE_URL(_[A-Z]+)?|SPACES_SECRET_KEY(_[A-Z]+)?|"
    r"AWS_SECRET_ACCESS_KEY|OPENAI_API_KEY(_[A-Z]+)?|SERPER_API_KEY(_[A-Z]+)?|SECRET_KEY_[A-Z]+|"
    r"REDIS_URL(_[A-Z]+)?)$"
)
# Strong tokens match anywhere (adsapp_testclientnextjs is genuinely web-facing).
# `ui` must be a whole segment: as a bare substring it matches "b-UI-ld" and
# "s-UI-te", so every CI job container (…-build) and every "suite" container was
# classified web-facing and then flagged for holding GITLAB_TOKEN — a false
# positive that failed real deploys and trains people to ignore this check.
WEB_FACING_NAME_RE = re.compile(r"(frontend|nextjs|next|web)|(?:^|[-_])ui(?:$|[-_])", re.I)

# GitLab CI containers on the droplet: the runner itself and the per-job
# containers it spawns (`runner-<tok>-project-<id>-concurrent-N-…`). They are not
# app containers — a CI job legitimately holds GITLAB_TOKEN and the whole rc,
# which is the entire point of it. Scanning them says nothing about the app's
# exposure. Relevant since `operationsdo runner` puts CI on the deploy target.
CI_RUNNER_NAME_RE = re.compile(r"(^|[-_])gitlab-runner|^runner-.+-project-\d+", re.I)


def _looks_random(name: str) -> bool:
    if not RANDOM_NAME_RE.match(name):
        return False
    # real binaries are lowercase words; random droppers mix case heavily (XXjDoPFI)
    upper = sum(c.isupper() for c in name)
    lower = sum(c.islower() for c in name)
    return upper >= 2 and lower >= 2 and not name.islower() and not name.istitle()


def _vt(v: str):
    m = re.match(r"^(\d+)\.(\d+)\.(\d+)", v or "")
    return tuple(int(x) for x in m.groups()) if m else None


def _below_floor(version: str, table: dict) -> bool:
    t = _vt(version)
    if not t:
        return False
    floor = table.get((t[0], t[1]))
    return bool(floor) and t < floor


# ── remote collectors ──────────────────────────────────────────────────────────────────────────

# One shell round-trip: for every container → for every host PID in it: pid|ppid|uid|comm|exe|cwd|cmdline
PROCS_CMD = r"""
for c in $(docker ps --format '{{.Names}}'); do
  img=$(docker inspect -f '{{.Config.Image}}' "$c" 2>/dev/null)
  cid=$(docker inspect -f '{{.Id}}' "$c" 2>/dev/null)
  for p in $(cat /sys/fs/cgroup/system.slice/docker-$cid.scope/cgroup.procs 2>/dev/null \
             || docker top "$c" -eo pid 2>/dev/null | tail -n +2); do
    [ -d /proc/$p ] || continue
    st=$(awk '/^PPid/{pp=$2} /^Uid/{u=$2} /^State/{s=$2} END{print pp"|"u"|"s}' /proc/$p/status 2>/dev/null)
    comm=$(cat /proc/$p/comm 2>/dev/null)
    exe=$(readlink /proc/$p/exe 2>/dev/null)
    cwd=$(readlink /proc/$p/cwd 2>/dev/null)
    cmd=$(tr '\0' ' ' < /proc/$p/cmdline 2>/dev/null | cut -c1-120)
    printf '%s\t%s\t%s\t%s\t%s\t%s\t%s\t%s\n' "$c" "$img" "$p" "$st" "$comm" "$exe" "$cwd" "$cmd"
  done
done
true
"""

# For every container: container|pid|local|remote|proc  (established TCP, from inside its netns)
CONNS_CMD = r"""
for c in $(docker ps --format '{{.Names}}'); do
  pid=$(docker inspect -f '{{.State.Pid}}' "$c" 2>/dev/null)
  [ -n "$pid" ] && [ "$pid" != "0" ] || continue
  nsenter -t "$pid" -n ss -Htnp state established 2>/dev/null | while read -r line; do
    printf '%s\t%s\n' "$c" "$line"
  done
done
true
"""

# For every container that has node_modules/next: container|image|next|react
NEXT_CMD = r"""
for c in $(docker ps --format '{{.Names}}'); do
  img=$(docker inspect -f '{{.Config.Image}}' "$c" 2>/dev/null)
  out=$(docker exec "$c" sh -c '
    for d in . /app /app/core /usr/src/app; do
      if [ -f "$d/node_modules/next/package.json" ]; then
        n=$(sed -n "s/.*\"version\": *\"\([^\"]*\)\".*/\1/p" "$d/node_modules/next/package.json" | head -1)
        r=$(sed -n "s/.*\"version\": *\"\([^\"]*\)\".*/\1/p" "$d/node_modules/react/package.json" 2>/dev/null | head -1)
        echo "$n|$r"; exit 0
      fi
    done; exit 3' 2>/dev/null)
  [ -n "$out" ] && printf '%s\t%s\t%s\n' "$c" "$img" "$out"
done
true
"""

# For every container: name|image|user|env-keys (space separated)  (keys only, never values)
ENV_CMD = r"""
for c in $(docker ps --format '{{.Names}}'); do
  printf '%s\t%s\t%s\t' "$c" "$(docker inspect -f '{{.Config.Image}}' "$c")" "$(docker inspect -f '{{.Config.User}}' "$c")"
  docker inspect -f '{{range .Config.Env}}{{println .}}{{end}}' "$c" | cut -d= -f1 | tr '\n' ' '
  echo
done
true
"""


# Host-level sweep (outside containers). Sections separated by "@@name" lines.
HOST_CMD = r"""
echo "@@sshd"; sshd -T 2>/dev/null | grep -Ei '^(passwordauthentication|permitrootlogin|kbdinteractiveauthentication) '
echo "@@procs"; for l in /proc/[0-9]*/exe; do t=$(readlink $l 2>/dev/null); case "$t" in *deleted*|/tmp/*|/dev/shm/*|/var/tmp/*) p=${l#/proc/}; p=${p%/exe}; printf '%s	%s	%s
' "$p" "$(cat /proc/$p/comm 2>/dev/null)" "$t";; esac; done
echo "@@tmpexec"; find /tmp /var/tmp /dev/shm -maxdepth 2 -type f -perm -u+x 2>/dev/null
echo "@@cron"; for u in $(cut -d: -f1 /etc/passwd); do crontab -l -u $u 2>/dev/null | grep -vE '^[[:space:]]*(#|$)' | sed "s/^/$u: /"; done; ls /etc/cron.d 2>/dev/null | grep -vE 'e2scrub_all|sysstat|placeholder|popularity-contest|certbot|\.placeholder' | sed 's#^#cron.d/#'
echo "@@units"; find /etc/systemd/system -maxdepth 1 -type f -newermt "-30 days" 2>/dev/null | grep -v ops-blocklist
echo "@@conns"; ss -Htn state established 2>/dev/null | awk '{print $4}' | grep -E ':(3333|4444|5555|7777|8888|9999|14444|33333|45560|45700|1337|31337|6666|6667)$'
echo "@@end"
true
"""
BENIGN_DELETED = ("systemd-logind", "agetty", "unattended-upgr", "networkd-dispat", "python3", "sshd", "dbus-daemon", "polkitd", "systemd", "rsyslogd", "cron")


def analyze_host(raw: str) -> list[dict]:
    """Findings from HOST_CMD output."""
    sections, cur = {}, None
    for ln in raw.splitlines():
        if ln.startswith("@@"):
            cur = ln[2:].strip(); sections[cur] = []
        elif cur:
            sections[cur].append(ln)
    f = []
    sshd = " ".join(sections.get("sshd", []))
    if re.search(r"passwordauthentication yes", sshd):
        f.append(dict(kind="sshd", reason="PasswordAuthentication yes — brute-forceable; run `operationsdo droplet harden ssh` (needs a key installed)"))
    if re.search(r"permitrootlogin yes", sshd):
        f.append(dict(kind="sshd", reason="PermitRootLogin yes — set prohibit-password (`operationsdo droplet harden ssh`)"))
    for ln in sections.get("procs", []):
        parts = ln.split("	")
        if len(parts) < 3:
            continue
        pid, comm, exe = parts
        if exe.endswith("(deleted)") and any(comm.startswith(b) for b in BENIGN_DELETED) and not exe.startswith(("/tmp", "/dev/shm", "/var/tmp")):
            continue  # package upgraded, daemon not restarted — not malware
        f.append(dict(kind="proc", pid=int(pid), comm=comm, exe=exe, reason="host process from tmp dir or deleted binary"))
    for ln in sections.get("tmpexec", []):
        f.append(dict(kind="tmpexec", path=ln, reason="executable file in a tmp dir"))
    for ln in sections.get("cron", []):
        f.append(dict(kind="cron", entry=ln, reason="crontab entry (verify it is yours)"))
    for ln in sections.get("units", []):
        f.append(dict(kind="unit", path=ln, reason="systemd unit modified in last 30d (verify)"))
    for ln in sections.get("conns", []):
        f.append(dict(kind="conn", peer=ln, reason="host connection to a miner/C2 port"))
    return f


# ── checks (pure functions over collector output — unit-testable) ──────────────────────────────

def analyze_procs(raw: str) -> list[dict]:
    """Return a list of findings from PROCS_CMD output."""
    findings = []
    for ln in raw.splitlines():
        parts = ln.split("\t")
        if len(parts) < 8:
            continue
        cname, img, pid, st, comm, exe, cwd, cmd = parts[:8]
        ppid, uid, state = (st.split("|") + ["", "", ""])[:3]
        if state == "Z":  # zombie: still worth reporting if suspicious name, but no exe to judge
            if _looks_random(comm) or comm in IMPERSONATED and not (IMPERSONATED[comm] and IMPERSONATED[comm] in img):
                findings.append(dict(container=cname, pid=int(pid), comm=comm, exe=exe, cmd=cmd,
                                     reason="zombie of suspicious process (respawn loop?)"))
            continue
        reasons = []
        if exe.endswith("(deleted)"):
            reasons.append("binary deleted after exec (fileless)")
        if any(exe.startswith(d) or exe.replace(" (deleted)", "").startswith(d) for d in SUSPICIOUS_EXE_DIRS):
            reasons.append(f"runs from {exe.split('/')[1]}/")
        if _looks_random(comm):
            reasons.append("random-looking name")
        if comm in IMPERSONATED:
            legit_img = IMPERSONATED[comm]
            if not legit_img or legit_img not in img:
                reasons.append(f"impersonates {comm} in a non-{comm} image")
        if reasons:
            findings.append(dict(container=cname, image=img, pid=int(pid), ppid=ppid, uid=uid, comm=comm,
                                 exe=exe, cwd=cwd, cmd=cmd.strip(), reason="; ".join(reasons)))
    return findings


def analyze_conns(raw: str, suspicious_pids: set[int] | None = None) -> list[dict]:
    """Findings from CONNS_CMD output. `ss -Htnp` line: Recv-Q Send-Q Local Peer users:(("name",pid=N,fd=M))"""
    findings = []
    suspicious_pids = suspicious_pids or set()
    for ln in raw.splitlines():
        if "\t" not in ln:
            continue
        cname, rest = ln.split("\t", 1)
        cols = rest.split()
        if len(cols) < 4:
            continue
        local, peer = cols[2], cols[3]
        m = re.search(r'\(\("([^"]+)",pid=(\d+)', rest)
        pname, pid = (m.group(1), int(m.group(2))) if m else ("?", 0)
        try:
            pport = int(peer.rsplit(":", 1)[1])
        except (ValueError, IndexError):
            pport = 0
        reasons = []
        if pid in suspicious_pids:
            reasons.append("owned by flagged process")
        if pport in MINING_C2_PORTS:
            reasons.append(f"peer port {pport} is a known miner/C2 port")
        if _looks_random(pname):
            reasons.append("random-looking process name")
        if reasons:
            findings.append(dict(container=cname, pid=pid, proc=pname, local=local, peer=peer,
                                 reason="; ".join(reasons)))
    return findings


def analyze_nextjs(raw: str) -> list[dict]:
    findings = []
    for ln in raw.splitlines():
        parts = ln.split("\t")
        if len(parts) != 3:
            continue
        cname, img, ver = parts
        nxt, _, rct = ver.partition("|")
        bad = []
        if _below_floor(nxt, NEXT_SAFE):
            bad.append(f"next {nxt} < {'.'.join(map(str, NEXT_SAFE[_vt(nxt)[:2]]))}")
        if _below_floor(rct, REACT_SAFE):
            bad.append(f"react {rct} < {'.'.join(map(str, REACT_SAFE[_vt(rct)[:2]]))}")
        findings.append(dict(container=cname, image=img, next=nxt, react=rct, vulnerable=bool(bad),
                             reason="; ".join(bad) if bad else "ok"))
    return findings


def analyze_env(raw: str, web_facing: set[str] | None = None) -> list[dict]:
    """Flag dangerous env keys in web-facing containers. `web_facing` may be filled from
    the procs collector (containers running next-server/node); the name regex is the fallback."""
    findings = []
    for ln in raw.splitlines():
        parts = ln.split("\t")
        if len(parts) < 4:
            continue
        cname, img, user, keys = parts[0], parts[1], parts[2], parts[3].split()
        if CI_RUNNER_NAME_RE.search(cname):
            continue
        is_web = (web_facing and cname in web_facing) or bool(WEB_FACING_NAME_RE.search(cname))
        if not is_web:
            continue
        bad = sorted(k for k in keys if DANGEROUS_ENV_RE.match(k))
        if bad:
            findings.append(dict(container=cname, image=img, count=len(keys), dangerous=bad,
                                 reason=f"{len(bad)} infra/cross-app secret(s) in a web-facing container "
                                        f"({len(keys)} env keys total — likely env_file: whole .env)"))
    return findings


# ── orchestration ──────────────────────────────────────────────────────────────────────────────

CHECKS = ("procs", "conns", "nextjs", "env", "host")


def collect(conn, which: list[str]) -> dict:
    out = {}
    if "procs" in which or "conns" in which or "env" in which:
        rc, o, _ = conn.run(PROCS_CMD, stream=False)
        out["procs_raw"] = o
    if "conns" in which:
        rc, o, _ = conn.run(CONNS_CMD, stream=False)
        out["conns_raw"] = o
    if "nextjs" in which:
        rc, o, _ = conn.run(NEXT_CMD, stream=False)
        out["next_raw"] = o
    if "env" in which:
        rc, o, _ = conn.run(ENV_CMD, stream=False)
        out["env_raw"] = o
    if "host" in which:
        rc, o, _ = conn.run(HOST_CMD, stream=False)
        out["host_raw"] = o
    return out


def analyze(raw: dict, which: list[str]) -> dict:
    res = {}
    procs = analyze_procs(raw.get("procs_raw", "")) if "procs" in which or "conns" in which else []
    if "procs" in which:
        res["procs"] = procs
    if "conns" in which:
        res["conns"] = analyze_conns(raw.get("conns_raw", ""), {f["pid"] for f in procs})
    if "nextjs" in which:
        res["nextjs"] = analyze_nextjs(raw.get("next_raw", ""))
    if "env" in which:
        web = set()
        for ln in raw.get("procs_raw", "").splitlines():
            p = ln.split("\t")
            if len(p) >= 5 and (p[4].startswith("next-server") or p[4] in ("node", "npm")):
                web.add(p[0])
        res["env"] = analyze_env(raw.get("env_raw", ""), web)
    if "host" in which:
        res["host"] = analyze_host(raw.get("host_raw", ""))
    return res


def flagged_count(res: dict) -> int:
    n = len(res.get("procs", [])) + len(res.get("conns", [])) + len(res.get("env", [])) + len(res.get("host", []))
    n += sum(1 for f in res.get("nextjs", []) if f["vulnerable"])
    return n


def render(res: dict) -> None:
    if "procs" in res:
        f = res["procs"]
        click.echo(f"  {'✗' if f else '✓'} procs — {len(f)} suspicious process(es)")
        for x in f:
            click.echo(f"      [{x['container']}] pid={x['pid']} {x['comm']!r} exe={x.get('exe','')} uid={x.get('uid','')} :: {x['reason']}")
    if "conns" in res:
        f = res["conns"]
        click.echo(f"  {'✗' if f else '✓'} conns — {len(f)} suspicious connection(s)")
        for x in f:
            click.echo(f"      [{x['container']}] {x['proc']}(pid {x['pid']}) {x['local']} -> {x['peer']} :: {x['reason']}")
    if "nextjs" in res:
        vuln = [x for x in res["nextjs"] if x["vulnerable"]]
        click.echo(f"  {'✗' if vuln else '✓'} nextjs — {len(res['nextjs'])} Next.js container(s), {len(vuln)} below RSC-RCE safe floor")
        for x in res["nextjs"]:
            mark = "✗" if x["vulnerable"] else "✓"
            click.echo(f"      {mark} [{x['container']}] next={x['next']} react={x['react']} :: {x['reason']}")
    if "env" in res:
        f = res["env"]
        click.echo(f"  {'✗' if f else '✓'} env — {len(f)} web-facing container(s) carrying infra secrets")
        for x in f:
            click.echo(f"      [{x['container']}] {', '.join(x['dangerous'][:8])}{' …' if len(x['dangerous']) > 8 else ''} :: {x['reason']}")
    if "host" in res:
        _render_host(res)


FORENSICS_CMD = r"""
F=/root/forensics-{label}; mkdir -p $F
for p in {pids}; do
  [ -d /proc/$p ] || continue
  cp /proc/$p/exe $F/exe_$p.bin 2>/dev/null; tr '\0' '\n' < /proc/$p/environ > $F/environ_$p.txt 2>/dev/null
  cp /proc/$p/maps $F/maps_$p.txt 2>/dev/null; cat /proc/$p/status > $F/status_$p.txt 2>/dev/null
  ls -la /proc/$p/fd > $F/fd_$p.txt 2>&1; tr '\0' ' ' < /proc/$p/cmdline > $F/cmdline_$p.txt 2>/dev/null
  nsenter -t $p -n ss -tnpa > $F/ss_$p.txt 2>&1
done
for c in {containers}; do
  docker top $c -eo pid,ppid,user,etime,pcpu,args > $F/top_$c.txt 2>&1
  docker diff $c > $F/diff_$c.txt 2>&1
  docker logs --since 72h --timestamps $c > $F/logs_$c.txt 2>&1
  docker inspect $c > $F/inspect_$c.json 2>&1
done
sha256sum $F/exe_*.bin > $F/SHA256SUMS 2>/dev/null
tar czf /root/forensics-{label}.tgz -C /root forensics-{label} && echo /root/forensics-{label}.tgz
"""


def capture_forensics(conn, res: dict, label: str, local_dir: str | None) -> str | None:
    """Preserve evidence for every flagged pid/container BEFORE killing anything. Returns the
    remote tarball path (and downloads it when local_dir is given / defaults to ./forensics)."""
    pids = sorted({x["pid"] for x in res.get("procs", []) if x["pid"]} | {x["pid"] for x in res.get("conns", []) if x["pid"]})
    containers = sorted({x["container"] for x in res.get("procs", [])} | {x["container"] for x in res.get("conns", [])})
    if not pids and not containers:
        return None
    cmd = FORENSICS_CMD.format(label=label, pids=" ".join(map(str, pids)), containers=" ".join(containers))
    rc, out, err = conn.run(cmd, stream=False)
    remote = out.strip().splitlines()[-1] if out.strip() else None
    if rc != 0 or not remote:
        click.echo(f"  ⚠ forensics capture failed: {err or out}")
        return None
    click.echo(f"  ✓ forensics bundle: {remote}")
    if local_dir is not None:
        import os
        os.makedirs(local_dir, exist_ok=True)
        dest = os.path.join(local_dir, os.path.basename(remote))
        try:
            sftp = conn.client.open_sftp()
            sftp.get(remote, dest)
            sftp.close()
            click.echo(f"  ✓ downloaded to {dest}")
        except Exception as e:  # noqa: BLE001 — never let a download hiccup abort quarantine
            click.echo(f"  ⚠ download failed ({e}); bundle remains on the droplet")
    return remote


def _render_host(res):
    f = res["host"]
    click.echo(f"  {'✗' if f else '✓'} host — {len(f)} finding(s) outside containers (procs/tmp/cron/units/conns/sshd)")
    for x in f:
        detail = x.get("exe") or x.get("path") or x.get("entry") or x.get("peer") or ""
        click.echo(f"      [{x['kind']}] {detail} :: {x['reason']}")


def quarantine(conn, res: dict) -> list[str]:
    """kill -9 every flagged PID (host PIDs) and stop the containers they lived in."""
    pids = sorted({x["pid"] for x in res.get("procs", []) if x["pid"]} | {x["pid"] for x in res.get("conns", []) if x["pid"]})
    containers = sorted({x["container"] for x in res.get("procs", [])} | {x["container"] for x in res.get("conns", [])})
    log = []
    if pids:
        conn.run("kill -9 " + " ".join(map(str, pids)) + " 2>/dev/null; true", stream=False)
        log.append(f"killed pids {pids}")
    if containers:
        conn.run("docker stop " + " ".join(containers), stream=False)
        log.append(f"stopped containers {containers}")
    return log


def run(ctx, checks: list[str], kill: bool = False, as_json: bool = False,
        forensics: bool = False, forensics_dir: str | None = None, label: str | None = None) -> None:
    config = ctx.obj.get("config")
    if config is None:
        raise click.UsageError(f"Config file not found: {ctx.obj.get('_config_path', '.operationsdorc')}")
    validate(config, ["DROPLET_IP", "DROPLET_USER"])
    unknown = [c for c in checks if c not in CHECKS]
    if unknown:
        raise click.UsageError(f"Unknown check(s): {', '.join(unknown)}. Known: {', '.join(CHECKS)}")
    selected = list(checks) or list(CHECKS)

    if not as_json:
        click.echo(f"Compromise scan ({config.get('DROPLET_IP', '?')}): {', '.join(selected)}" + ("  [--kill]" if kill else ""))
    if ctx.obj["dry_run"]:
        click.echo("[dry-run] would collect: " + ", ".join(selected))
        return

    with SSHConnection(
        host=config["DROPLET_IP"], user=config["DROPLET_USER"],
        password=config.get("DROPLET_PASSWORD", ""), pkey=load_private_key(config),
        verbose=ctx.obj["verbose"],
    ) as conn:
        if kill:
            tenancy.refuse_host_owned("scan --kill", config, conn)
        res = analyze(collect(conn, selected), selected)
        actions = []
        if forensics and (res.get("procs") or res.get("conns")):
            import datetime as _dt
            lbl = label or _dt.datetime.utcnow().strftime("%Y-%m-%dT%H%M%SZ")
            remote = capture_forensics(conn, res, lbl, forensics_dir if forensics_dir is not None else "forensics")
            if remote:
                actions.append(f"forensics {remote}")
        if kill and (res.get("procs") or res.get("conns")):
            actions += quarantine(conn, res)

    if as_json:
        click.echo(json.dumps({"results": res, "flagged": flagged_count(res), "actions": actions}, indent=2))
    else:
        render(res)
        for a in actions:
            click.echo(f"  ⚠ quarantine: {a}")
    n = flagged_count(res)
    if n:
        raise click.ClickException(f"Scan flagged {n} item(s).")
    if not as_json:
        click.echo("Scan clean.")
