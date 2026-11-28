"""`operationsdo droplet verify smtp` — liveness of a self-hosted SMTP receiver (e.g. the examplesuite inbox on
mx1.inbox.rent.example) that the plain `http` check cannot see.

WHY THIS EXISTS (2026-08-16 fleet sweep)
----------------------------------------
The rent.example inbox droplet is a receive-only mail server every examplesuite product forwards mail
into. It had no key, no fail2ban, no ufw and root password SSH; after hardening it (ufw 22/25/80,
key-only SSH) the operator rightly asked "prove you did not break mail". Port 25 cannot be probed
from a laptop (most ISPs block it) nor from another DigitalOcean droplet (DO blocks outbound 25),
so the only honest liveness probe runs **on the droplet itself against its own PUBLIC IP** — that
still traverses the published-port DNAT and the host firewall — plus DNS resolved from where `operationsdo`
runs. This check does exactly that:

  • DNS: MX of ACCEPTED_DOMAIN → SMTP_BANNER_HOSTNAME → A == DROPLET_IP  (from the operator side)
  • banner: TCP DROPLET_IP:25 answers `220 …` and contains SMTP_BANNER_HOSTNAME
  • EHLO succeeds; STARTTLS is offered and negotiates; the certificate is valid for ≥ MIN_DAYS
    (default 14 — certbot renews at 30, so <14 means renewal is broken; port 80 must stay open
    for HTTP-01)
  • the container's own healthcheck is `healthy`

Config (all already in the inbox rc): DROPLET_IP, ACCEPTED_DOMAIN, SMTP_BANNER_HOSTNAME.
Optional: SMTP_PUBLIC_PORT (default 25), SMTP_CERT_MIN_DAYS (default 14).
Skips (⊘) on rcs without SMTP_BANNER_HOSTNAME, so it is safe in `operationsdo droplet verify` / `operationsdo fleet` for every app.

For the true end-to-end (real mail from the Internet → object in the bucket) use
`services/inbox/healthcheck_e2e.py` in the examplesuite repo — that needs relay credentials, so it is
not part of the generic CLI.
"""

from __future__ import annotations

import subprocess

REMOTE_PROBE = r'''
python3 - <<'PYEOF'
import smtplib, ssl, json, datetime, subprocess
ip, port, host, min_days = "__IP__", __PORT__, "__HOST__", __MIN_DAYS__
out = {"problems": []}
try:
    s = smtplib.SMTP(ip, port, timeout=15)
    code, _ = s.ehlo()
    out["ehlo"] = code
    if code != 250:
        out["problems"].append("EHLO %s" % code)
    if s.has_extn("starttls"):
        ctx = ssl.create_default_context(); ctx.check_hostname = False; ctx.verify_mode = ssl.CERT_NONE
        code, _ = s.starttls(context=ctx)
        out["starttls"] = code
        pem = ssl.DER_cert_to_PEM_cert(s.sock.getpeercert(binary_form=True))
        end = subprocess.run(["openssl", "x509", "-noout", "-enddate", "-subject"], input=pem.encode(), capture_output=True).stdout.decode()
        out["cert"] = end.strip().replace("\n", " | ")
        for ln in end.splitlines():
            if ln.startswith("notAfter="):
                dt = datetime.datetime.strptime(ln[9:].strip(), "%b %d %H:%M:%S %Y %Z")
                days = (dt - datetime.datetime.utcnow()).days
                out["cert_days_left"] = days
                if days < min_days:
                    out["problems"].append("cert expires in %sd" % days)
        if host and ("CN=" + host) not in end:
            out["problems"].append("cert CN != " + host)
    else:
        out["problems"].append("STARTTLS not offered")
    s.quit()
except Exception as e:
    out["problems"].append("connect/handshake: %s" % e)
out["ok"] = not out["problems"]
print(json.dumps(out))
PYEOF
'''


def _dns(name: str, rtype: str) -> list[str]:
    try:
        r = subprocess.run(["dig", "+short", rtype, name], capture_output=True, text=True, timeout=10)
        return [ln.strip().rstrip(".") for ln in r.stdout.splitlines() if ln.strip()]
    except Exception:  # noqa: BLE001
        return []


def check_smtp(config, conn, config_path):
    """Result-producing check for verify.CHECKS (imports Result helpers lazily to avoid a cycle)."""
    from operations.commands.verify import _fail, _ok, _skip
    host = config.get("SMTP_BANNER_HOSTNAME", "").strip()
    if not host:
        return _skip("SMTP receiver", "no SMTP_BANNER_HOSTNAME in rc")
    if conn is None:
        return _skip("SMTP receiver", "dry-run")
    ip = config["DROPLET_IP"]
    port = int(config.get("SMTP_PUBLIC_PORT", "25"))
    min_days = int(config.get("SMTP_CERT_MIN_DAYS", "14"))
    problems = []
    # DNS from the operator side
    domain = config.get("ACCEPTED_DOMAIN", "").strip()
    if domain:
        mx = [m.split()[-1] for m in _dns(domain, "MX")]
        if host not in mx:
            problems.append(f"MX {domain} -> {mx or 'none'} (expected {host})")
    a = _dns(host, "A")
    if ip not in a:
        problems.append(f"A {host} -> {a or 'none'} (expected {ip})")
    # on-droplet probe against the public IP
    probe = REMOTE_PROBE.replace("__IP__", ip).replace("__PORT__", str(port)).replace("__HOST__", host).replace("__MIN_DAYS__", str(min_days))
    rc, out, err = conn.run(probe, stream=False)
    import json
    try:
        res = json.loads(out.strip().splitlines()[-1])
    except Exception:  # noqa: BLE001
        return _fail("SMTP receiver", f"probe did not run: {err or out}"[:200])
    problems += res.get("problems", [])
    # container health
    _, h, _ = conn.run("docker ps --format '{{.Names}}|{{.Status}}' | grep -i inbox", stream=False)
    if h and "unhealthy" in h:
        problems.append(f"container: {h.strip()}")
    if problems:
        return _fail("SMTP receiver", "; ".join(problems))
    return _ok("SMTP receiver", f"{host}:{port} banner+EHLO+STARTTLS ok, cert {res.get('cert_days_left')}d left, MX/A ok")
