"""Create and inspect droplets through the DigitalOcean v2 API.

Why this is separate from ``operationsdo api droplets``
----------------------------------------------
``api-droplets`` asks operations.do, whose per-client API keys are scoped to one
client — so on a project rc it answers ``403 Insufficient scope`` for anything
account-wide. These commands use the account's own DigitalOcean token from ``doctl`` / the environment (the same one
behind ``operationsdo do databases`` and ``operationsdo do apps``), so they see the whole fleet and can create.

Creating a droplet is the one ``operationsdo`` command that starts a recurring bill, so it
confirms by default, prints the monthly price before asking, and refuses to make a
second droplet with a name that already exists — a duplicate name is almost always a
re-run of a command that already worked, and paying twice for that is a bad way to
find out.
"""

from __future__ import annotations

import json
import time
from datetime import datetime

import click

from operations.do_client import client_from_ctx

#: Sensible defaults for a small app droplet in this fleet.
DEFAULT_IMAGE = "ubuntu-24-04-x64"
DEFAULT_REGION = "fra1"
DEFAULT_SIZE = "s-1vcpu-2gb"


@click.group("droplet")
@click.pass_context
def droplet_group(ctx):
    """Droplets: the rc's droplet (verify, ping, status, ssh, logs, harden, scan, ...) and
    account-wide create / list / destroy / reap / sizes via the DigitalOcean API."""


def _deadline(droplet: dict, prefix: str) -> int | None:
    """The unix-seconds deadline carried in a `<prefix>:<ts>` tag, if there is one."""
    for t in droplet.get("tags") or []:
        if t.startswith(f"{prefix}:"):
            try:
                return int(t.split(":", 1)[1])
            except ValueError:
                return None
    return None


@droplet_group.command("list")
@click.option("--tag", help="Only show droplets carrying this tag.")
@click.option("--ttl-tag-prefix", default="dsttl", show_default=True,
              help="Tag prefix holding a unix-seconds deadline, e.g. dsttl:1759000000.")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API objects.")
@click.pass_context
def list_droplets(ctx, tag, ttl_tag_prefix, as_json):
    """List droplets with their AGE and their deadline — what a bill is actually made of.

        operationsdo droplet list
        operationsdo droplet list --tag dataset-harvest

    AGE and TTL are here because the inventory without them cannot answer the only urgent
    question: is anything billing that should not be. An ephemeral fleet's expensive failure is
    not a crash, it is an orphan — a box whose owner forgot it, charging by the hour — and the
    deadline lives in a TAG precisely so this still works when whatever created the droplet has
    lost its records. `OVERDUE` means `operationsdo droplet reap` has something to do.
    """
    client = client_from_ctx(ctx)
    droplets = client.paginate("/droplets", "droplets")
    if tag:
        droplets = [d for d in droplets if tag in (d.get("tags") or [])]
    if as_json:
        click.echo(json.dumps(droplets, indent=2))
        return

    now = int(time.time())
    click.echo(f"  {'NAME':26s} {'SIZE':18s} {'REGION':8s} {'IP':16s} {'STATUS':9s} "
               f"{'AGE':>7s} {'TTL':>9s}")
    overdue = 0
    for d in sorted(droplets, key=lambda x: x.get("name", "")):
        ip = next((n["ip_address"] for n in (d.get("networks", {}).get("v4") or [])
                   if n.get("type") == "public"), "-")
        age = "-"
        created = d.get("created_at")
        if created:
            try:
                born = int(datetime.fromisoformat(
                    created.replace("Z", "+00:00")).timestamp())
                age = f"{(now - born) / 3600:.0f}h"
            except ValueError:
                age = "-"
        deadline = _deadline(d, ttl_tag_prefix)
        if deadline is None:
            ttl = "-"
        elif deadline < now:
            ttl = f"-{(now - deadline) / 3600:.0f}h"
            overdue += 1
        else:
            ttl = f"{(deadline - now) / 3600:.0f}h"
        line = (f"  {d.get('name',''):26s} {d.get('size_slug',''):18s} "
                f"{(d.get('region') or {}).get('slug',''):8s} {ip:16s} "
                f"{d.get('status',''):9s} {age:>7s} {ttl:>9s}")
        click.echo(click.style(line, fg="red") if deadline and deadline < now else line)
    click.echo(f"\n{len(droplets)} droplet(s)"
               + (f", {click.style(str(overdue) + ' OVERDUE', fg='red')}"
                  f" — `operationsdo droplet reap --tag <tag>`" if overdue else ""))


@droplet_group.command("sizes")
@click.option("--region", default=DEFAULT_REGION, show_default=True)
@click.option("--max-price", type=float, default=30.0, show_default=True,
              help="Hide plans above this monthly price.")
@click.pass_context
def list_sizes(ctx, region, max_price):
    """Plans available in a region, cheapest first, with the monthly price."""
    client = client_from_ctx(ctx)
    sizes = [s for s in client.paginate("/sizes", "sizes")
             if s.get("available") and region in (s.get("regions") or [])
             and (s.get("price_monthly") or 0) <= max_price]
    click.echo(f"  {'SLUG':22s} {'vCPU':>5} {'RAM':>8} {'DISK':>7} {'$/mo':>7}")
    for s in sorted(sizes, key=lambda x: x.get("price_monthly", 0)):
        click.echo(f"  {s.get('slug',''):22s} {s.get('vcpus',0):>5} "
                   f"{s.get('memory',0):>7}M {s.get('disk',0):>6}G {s.get('price_monthly',0):>7.2f}")


@droplet_group.command("create")
@click.argument("name")
@click.option("--size", default=DEFAULT_SIZE, show_default=True, help="Plan slug (`operationsdo droplet sizes`).")
@click.option("--region", default=DEFAULT_REGION, show_default=True)
@click.option("--image", default=DEFAULT_IMAGE, show_default=True)
@click.option("--ssh-key", "ssh_keys", multiple=True,
              help="SSH key name, fingerprint or id to install. Repeatable. "
                   "Default: every key on the account.")
@click.option("--tag", "tags", multiple=True, help="Tag to apply. Repeatable.")
@click.option("--no-monitoring", is_flag=True, help="Skip the DO monitoring agent.")
@click.option("--wait/--no-wait", default=True, show_default=True,
              help="Block until the droplet is active and has a public IP.")
@click.option("--yes", is_flag=True, help="Skip the cost confirmation.")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API object.")
@click.pass_context
def create_droplet(ctx, name, size, region, image, ssh_keys, tags, no_monitoring, wait, yes, as_json):
    """Create a droplet. THIS STARTS A RECURRING BILL.

        operationsdo droplet create serveapp-prod --size s-1vcpu-2gb --region fra1

    Installs every SSH key on the account unless ``--ssh-key`` narrows it, because a
    droplet created with no key at all is only reachable by the emailed root password
    — and that is both a worse credential and one `operationsdo droplet harden` will later disable.

    Prints the IP on success. Put that in the rc's ``DROPLET_IP``, then:
    ``operationsdo droplet setup`` → ``operationsdo droplet harden`` → ``operationsdo droplet setup-key``.
    """
    client = client_from_ctx(ctx)

    existing = [d for d in client.paginate("/droplets", "droplets") if d.get("name") == name]
    if existing:
        d = existing[0]
        ip = next((n["ip_address"] for n in (d.get("networks", {}).get("v4") or [])
                   if n.get("type") == "public"), "-")
        click.echo(f"Droplet {name!r} already exists (id {d.get('id')}, {ip}). Nothing created.")
        return

    price = next((s.get("price_monthly") for s in client.paginate("/sizes", "sizes")
                  if s.get("slug") == size), None)

    account_keys = list(client.paginate("/account/keys", "ssh_keys"))
    if ssh_keys:
        # The API takes an id or a fingerprint, NEVER a name — a name is rejected with
        # a flat `422 ... are invalid key identifiers for Droplet creation`, which does
        # not say that naming is the problem. Resolve here so `--ssh-key` accepts what
        # its help promises, and say which names exist when it does not match.
        keys = []
        for given in ssh_keys:
            match = next(
                (k for k in account_keys
                 if given in (str(k.get("id")), k.get("name"), k.get("fingerprint"))),
                None,
            )
            if match is None:
                available = ", ".join(sorted(k.get("name", "?") for k in account_keys)) or "none"
                raise click.UsageError(
                    f"No SSH key on the account matches {given!r}. "
                    f"Available: {available}"
                )
            keys.append(str(match["id"]))
    else:
        keys = [str(k.get("id")) for k in account_keys]
        if not keys:
            click.secho("No SSH keys on the account — the droplet will only accept the "
                        "root password DigitalOcean emails you.", fg="yellow")

    cost = f"${price:.2f}/month" if price is not None else "an unknown monthly price"
    if not yes:
        click.confirm(
            f"Create droplet {name!r} — {size} in {region}, {image} — at {cost}?",
            abort=True,
        )

    body = {
        "name": name,
        "region": region,
        "size": size,
        "image": image,
        "ssh_keys": keys,
        "monitoring": not no_monitoring,
        "tags": list(tags),
    }
    droplet = (client.post("/droplets", body) or {}).get("droplet") or {}
    droplet_id = droplet.get("id")
    click.echo(f"Created droplet {name!r} (id {droplet_id}) — {size} in {region}, {cost}.")

    if not wait:
        if as_json:
            click.echo(json.dumps(droplet, indent=2))
        return

    click.echo("Waiting for it to come up...", nl=False)
    ip = None
    deadline = time.time() + 300
    while time.time() < deadline:
        time.sleep(5)
        click.echo(".", nl=False)
        current = (client.get(f"/droplets/{droplet_id}") or {}).get("droplet") or {}
        if current.get("status") == "active":
            ip = next((n["ip_address"] for n in (current.get("networks", {}).get("v4") or [])
                       if n.get("type") == "public"), None)
            if ip:
                droplet = current
                break
    click.echo()

    if not ip:
        raise click.ClickException(
            f"Droplet {name!r} (id {droplet_id}) did not report an active public IP within 5 "
            f"minutes. It may still be building — check `operationsdo droplet list`."
        )

    if as_json:
        click.echo(json.dumps(droplet, indent=2))
        return

    click.secho(f"\n  {name}  {ip}  ({size}, {region})\n", fg="green")
    click.echo("  Next:")
    click.echo(f"    1. put DROPLET_IP={ip} in the rc's [production] section")
    click.echo("    2. operationsdo -c <rc> -t production setup      # docker + compose")
    click.echo("    3. operationsdo -c <rc> -t production harden     # fail2ban, ufw, swap")
    click.echo("    4. operationsdo -c <rc> -t production setup-key  # key auth, then harden ssh")


@droplet_group.command("destroy")
@click.argument("target")
@click.option("--yes", is_flag=True, help="Skip the confirmation.")
@click.pass_context
def destroy_droplet(ctx, target, yes):
    """Destroy a droplet by id or exact name, and VERIFY it is gone.

        operationsdo droplet destroy ds-taxi-5892aacb
        operationsdo droplet destroy 604053354 --yes

    Resolves a name to exactly one droplet and refuses an ambiguous match, because the failure mode
    here is unrecoverable: the disk goes with the droplet and there is no undo. The verification
    matters as much as the delete — a 204 from the API is an accepted request, not a destroyed
    machine, so this polls until the droplet 404s and says so plainly if it does not.
    """
    client = client_from_ctx(ctx)
    droplets = client.paginate("/droplets", "droplets")

    if target.isdigit():
        matches = [d for d in droplets if str(d.get("id")) == target]
    else:
        matches = [d for d in droplets if d.get("name") == target]
    if not matches:
        raise click.ClickException(f"no droplet matches {target!r}")
    if len(matches) > 1:
        names = ", ".join(f"{d['name']}#{d['id']}" for d in matches)
        raise click.ClickException(f"{target!r} is ambiguous: {names}. Use the id.")

    d = matches[0]
    ip = next((n["ip_address"] for n in (d.get("networks", {}).get("v4") or [])
               if n.get("type") == "public"), "-")
    click.echo(f"  {d['name']}  id {d['id']}  {d.get('size_slug')}  {ip}")
    click.echo(f"  tags: {', '.join(d.get('tags') or []) or 'none'}")
    click.echo(click.style("  This deletes the droplet AND its disk. There is no undo.",
                           fg="red"))
    if not yes:
        click.confirm("  Destroy it?", abort=True)

    client.delete(f"/droplets/{d['id']}")
    for _ in range(12):
        time.sleep(5)
        try:
            client.get(f"/droplets/{d['id']}")
        except click.ClickException:          # a 404 raises here, and that IS the success signal
            click.echo(click.style(f"✓ destroyed {d['name']} (404 confirmed)", fg="green"))
            return
    raise click.ClickException(
        f"droplet {d['id']} still answers 60s after DELETE — check the DigitalOcean console"
    )


@droplet_group.command("reap")
@click.option("--tag", required=True, help="Only consider droplets carrying this tag.")
@click.option("--ttl-tag-prefix", default="dsttl", show_default=True,
              help="Tag prefix holding a unix-seconds deadline, e.g. dsttl:1759000000.")
@click.option("--dry-run", is_flag=True, help="Show what would be destroyed and stop.")
@click.option("--yes", is_flag=True)
@click.pass_context
def reap_droplets(ctx, tag, ttl_tag_prefix, dry_run, yes):
    """Destroy tagged droplets whose deadline has passed.

        operationsdo droplet reap --tag dataset-harvest --dry-run

    For fleets of ephemeral machines, where the expensive failure is not a crash but an orphan: a
    box whose owner forgot it, billing by the hour. The deadline lives in a TAG rather than in any
    database, so this still works when whatever created the droplet has lost its records entirely —
    which is exactly the situation where a droplet goes unnoticed.
    """
    client = client_from_ctx(ctx)
    droplets = [d for d in client.paginate("/droplets", "droplets")
                if tag in (d.get("tags") or [])]
    now = int(time.time())

    expired = []
    for d in droplets:
        deadline = _deadline(d, ttl_tag_prefix)
        if deadline is not None and deadline < now:
            expired.append((d, deadline))

    click.echo(f"  {len(droplets)} droplet(s) tagged {tag!r}; {len(expired)} past deadline")
    for d, deadline in expired:
        overdue = (now - deadline) // 3600
        click.echo(f"    {d['name']:28s} id {d['id']:>10}  {overdue}h overdue")
    if not expired:
        return
    if dry_run:
        click.echo("  dry run — nothing destroyed")
        return
    if not yes:
        click.confirm(f"  Destroy {len(expired)} droplet(s)?", abort=True)
    for d, _ in expired:
        client.delete(f"/droplets/{d['id']}")
        click.echo(click.style(f"  ✓ destroyed {d['name']}", fg="green"))
