"""`operationsdo droplet block-ip` — drop traffic to/from attacker IPs on the droplet, incl. from inside containers.

WHY THIS EXISTS (2026-08-16 ads.example incident)
-------------------------------------------------
Two containers were beaconing to a miner C2 (`198.51.100.47:33333`, `198.51.100.45:443`,
`198.51.100.193:443`). `ufw` does NOT help here: Docker inserts its own FORWARD rules ahead of
ufw's, so container egress bypasses the host firewall policy. The only chain Docker guarantees
to honour for user rules is `DOCKER-USER`. During containment we ran by hand:

    iptables -I DOCKER-USER -d <ip> -j DROP     # container -> C2
    iptables -I DOCKER-USER -s <ip> -j DROP     # C2 -> container
    iptables -I OUTPUT      -d <ip> -j DROP     # host itself -> C2

…which is (a) easy to get wrong under pressure, (b) NOT persistent — a reboot forgets it. This
command applies exactly those rules idempotently and can persist them via a tiny systemd unit
that re-applies `/etc/ops/blocklist.txt` after docker starts.

    operationsdo -c <rc> -t production block-ip 198.51.100.47 198.51.100.45        # apply now (idempotent)
    operationsdo -c <rc> -t production block-ip 198.51.100.47 --persist            # + survive reboot
    operationsdo -c <rc> -t production block-ip 198.51.100.47 --unblock            # remove (and from list)
    operationsdo -c <rc> -t production block-ip --list                            # show current DROPs
    operationsdo --dry-run ...                                                    # print commands only

Pairs with `operationsdo droplet scan`: the `conns` finding tells you the peer IPs; block them here, then
`operationsdo droplet scan --kill`.
"""

from __future__ import annotations

import ipaddress

import click

from operations import tenancy

from operations.config import validate
from operations.ssh import SSHConnection, load_private_key

BLOCKLIST = "/etc/ops/blocklist.txt"
UNIT = "/etc/systemd/system/ops-blocklist.service"
UNIT_TEXT = f"""[Unit]
Description=ops: re-apply attacker IP blocklist (DOCKER-USER + OUTPUT DROP)
After=docker.service network-online.target
Wants=network-online.target

[Service]
Type=oneshot
ExecStart=/bin/sh -c 'iptables -N DOCKER-USER 2>/dev/null; while read ip; do [ -n "$ip" ] || continue; \\
  iptables -C DOCKER-USER -d $ip -j DROP 2>/dev/null || iptables -I DOCKER-USER -d $ip -j DROP; \\
  iptables -C DOCKER-USER -s $ip -j DROP 2>/dev/null || iptables -I DOCKER-USER -s $ip -j DROP; \\
  iptables -C OUTPUT -d $ip -j DROP 2>/dev/null || iptables -I OUTPUT -d $ip -j DROP; done < {BLOCKLIST}'
RemainAfterExit=yes

[Install]
WantedBy=multi-user.target
"""


def rules_for(ip: str, unblock: bool = False) -> list[str]:
    op = "-D" if unblock else "-I"
    if unblock:
        return [f"iptables -D DOCKER-USER -d {ip} -j DROP 2>/dev/null; iptables -D DOCKER-USER -s {ip} -j DROP 2>/dev/null; "
                f"iptables -D OUTPUT -d {ip} -j DROP 2>/dev/null; true"]
    return [
        f"iptables -C DOCKER-USER -d {ip} -j DROP 2>/dev/null || iptables {op} DOCKER-USER -d {ip} -j DROP",
        f"iptables -C DOCKER-USER -s {ip} -j DROP 2>/dev/null || iptables {op} DOCKER-USER -s {ip} -j DROP",
        f"iptables -C OUTPUT -d {ip} -j DROP 2>/dev/null || iptables {op} OUTPUT -d {ip} -j DROP",
    ]


def run(ctx, ips: tuple[str, ...], persist: bool, unblock: bool, list_only: bool) -> None:
    config = ctx.obj.get("config")
    if config is None:
        raise click.UsageError("Config file not found (use -c / -t).")
    validate(config, ["DROPLET_IP", "DROPLET_USER"])
    for ip in ips:
        try:
            ipaddress.ip_address(ip)
        except ValueError:
            raise click.UsageError(f"not an IP address: {ip}")
    if not ips and not list_only:
        raise click.UsageError("give at least one IP, or --list")
    dry = ctx.obj["dry_run"]

    cmds: list[str] = []
    for ip in ips:
        cmds += rules_for(ip, unblock=unblock)
    if persist and ips:
        cmds.append("mkdir -p /etc/ops && touch " + BLOCKLIST)
        for ip in ips:
            if unblock:
                cmds.append(f"sed -i '/^{ip}$/d' {BLOCKLIST}")
            else:
                cmds.append(f"grep -qxF '{ip}' {BLOCKLIST} || echo '{ip}' >> {BLOCKLIST}")
        cmds.append(f"cat > {UNIT} <<'EOF'\n{UNIT_TEXT}EOF\nsystemctl daemon-reload && systemctl enable ops-blocklist.service >/dev/null 2>&1 && echo persisted")
    show = "iptables -S DOCKER-USER 2>/dev/null | grep DROP; iptables -S OUTPUT | grep DROP; " \
           f"[ -f {BLOCKLIST} ] && echo '--- {BLOCKLIST}' && cat {BLOCKLIST}; true"

    if dry:
        for c in cmds:
            click.echo(f"[dry-run] {c}")
        return
    with SSHConnection(host=config["DROPLET_IP"], user=config["DROPLET_USER"],
                       password=config.get("DROPLET_PASSWORD", ""), pkey=load_private_key(config),
                       verbose=ctx.obj["verbose"]) as ssh:
        if not list_only:
            tenancy.refuse_host_owned("block-ip", config, ssh)
        for c in cmds:
            rc, out, err = ssh.run(c, stream=False)
            if rc != 0 and "true" not in c:
                raise click.ClickException(f"failed: {c}\n{err or out}")
        _, out, _ = ssh.run(show, stream=False)
    verb = "unblocked" if unblock else "blocked"
    if ips:
        click.echo(f"✓ {verb}: {', '.join(ips)}" + ("  (persists across reboots)" if persist else "  (NOT persisted — add --persist)"))
    click.echo("current DROP rules:")
    for ln in out.strip().splitlines():
        click.echo(f"    {ln}")
