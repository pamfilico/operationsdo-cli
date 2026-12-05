"""DNS management commands via SDK endpoints."""

import json
from pathlib import Path

import os

import click

from operations.ops_api import Api, api_base
from operations.dns_logic import (
    ensure_caddy_records,
    expected_caddy_a_records,
    fetch_domain_records,
    format_caddy_routing_summary,
    verify_caddy_records,
)


#: Which rc keys name the client whose DNS grants a client-scoped key carries. The key's own
#: client — NOT OPERATIONS_GITLAB_CLIENT, which may be the suite parent.
DNS_CLIENT_KEYS = ("OPERATIONS_CLIENT_ID", "OPERATIONS_CLIENT")


class _DnsClient:
    """The DNS paths the commands use, answered through the operations.do SDK.

    Two modes, picked from the rc — never a DigitalOcean token:

    * **client** (the rc names its client, ``OPERATIONS_CLIENT_ID``): the per-client routes
      ``/sdk/dns/clients/<client>/…``, authorised by the key's grants
      ``client:<slug>:dns:<zone-or-name>:read|write``. This is every app rc.
    * **account** (no client in the rc): the account-wide ``/sdk/dns/*`` routes, for a key with
      the ``dns`` / ``dns:read`` / ``dns:write`` scope.

    When the key lacks the grant, operations.do's own message is shown as is (it names the exact
    scope to add — ``operationsdo client key grant`` adds it).
    """

    def __init__(self, config: dict | None):
        config = config or {}
        # The rc's own key first; with no rc (or no key in it), the temporary account key
        # `operationsdo admin token -- operationsdo do dns …` hands over in the environment.
        api_key = ((config.get("OPERATIONS_API_KEY") or "").strip()
                   or (os.environ.get("OPERATIONS_ADMIN_TOKEN") or "").strip())
        if not api_key:
            raise click.ClickException(
                "No OPERATIONS_API_KEY in the rc. DNS goes through operations.do with the app's own "
                "key — no DigitalOcean token is used."
            )
        base = api_base(config)
        api = Api(base, api_key)
        self.client = next((config[k].strip() for k in DNS_CLIENT_KEYS
                            if (config.get(k) or "").strip()), None)
        api.client_id = self.client
        self.dns = api.sdk.dns
        self.mode = "client" if self.client else "account"

    def get(self, path, params=None):
        params = params or {}
        if path == "/sdk/dns/domains":
            if self.mode == "client":
                return [{"name": z.get("zone"), "access": z.get("access"), "names": z.get("names")}
                        for z in self.dns.zones()]
            return self.dns.account_zones()
        if path == "/sdk/dns/records":
            domain = params.get("domain")
            if self.mode == "client":
                return self.dns.records(domain=domain)
            return self.dns.account_records(domain)
        raise click.UsageError(f"{path} is not a DNS path")

    def post(self, path, json_body=None):
        body = dict(json_body or {})
        if path == "/sdk/dns/domains":
            if self.mode == "client":
                raise click.ClickException(
                    "Creating a zone is account-wide: it needs a key with the `dns:write` scope and "
                    f"no client in the rc. This rc speaks for client {self.client!r}."
                )
            return self.dns.add_zone(body.get("domain") or body.get("name"))
        if path == "/sdk/dns/records":
            domain = body.pop("domain", None)
            group = body.pop("group", None)
            kind, name, data = body.pop("type", "A"), body.pop("name", "@"), body.pop("data")
            ttl = body.pop("ttl", 300)
            if self.mode == "client":
                return self.dns.create(kind, name, data, ttl=ttl, domain=domain, **body)
            return self.dns.account_create(domain, kind, name, data, ttl=ttl,
                                           priority=body.get("priority"), group=group)
        raise click.UsageError(f"{path} is not a DNS path")

    def delete(self, path, json_body=None):
        body = dict(json_body or {})
        if path == "/sdk/dns/records":
            domain, record_id = body.get("domain"), body.get("record_id")
            if self.mode == "client":
                return self.dns.delete(int(record_id), domain=domain)
            return self.dns.account_delete(domain, record_id)
        raise click.UsageError(f"{path} is not a DNS path")


def _client(ctx) -> "_DnsClient":
    return _DnsClient(ctx.obj["config"])


@click.group("dns")
@click.pass_context
def dns_group(ctx):
    """Manage DNS domains and records via the operations.do API."""
    pass


@dns_group.command("grant")
@click.argument("name")
@click.option("--write", is_flag=True, help="Also create / update / delete (default: read only).")
@click.option("--session", default=None, help="The owner's dashboard session token.")
@click.option("--owner", default=None, help="The account owner's email (local operations.do).")
@click.option("--api-url", "api_url", default=None)
@click.pass_context
def dns_grant(ctx, name, write, session, owner, api_url):
    """Give the rc's OWN key DNS access to NAME (a zone, or a name inside one).

    Adds ``client:<OPERATIONS_CLIENT_ID>:dns:<NAME>:read|write`` to the key in this rc — the same
    key the app's CI variable holds, so nothing needs rotating. Same rules as
    ``operationsdo client key grant`` (owner session, or the local operations.do).
    """
    from operations.commands.client_keys import change_scopes, print_key, rc_key_prefix

    config = ctx.obj["config"]
    client = next((config[k].strip() for k in DNS_CLIENT_KEYS if (config.get(k) or "").strip()), None)
    if not client:
        raise click.ClickException("The rc has no OPERATIONS_CLIENT_ID — the grant is per client.")
    scope = f"client:{client}:dns:{name.strip().lower().rstrip('.')}:{'write' if write else 'read'}"
    if ctx.obj.get("dry_run"):
        return click.echo(f"would add {scope} to the rc's key")
    print_key(change_scopes(config, rc_key_prefix(config), add=[scope], session=session,
                            owner=owner, api_url=api_url), False)


@dns_group.command("list-domains")
@click.pass_context
def list_domains(ctx):
    """List all DigitalOcean domains."""
    data = _client(ctx).get("/sdk/dns/domains")
    if isinstance(data, list):
        for d in data:
            click.echo(d.get("name", d))
    else:
        click.echo(json.dumps(data, indent=2))


@dns_group.command("add-domain")
@click.option("--domain", required=True, help="Domain name to add.")
@click.pass_context
def add_domain(ctx, domain):
    """Add a domain to DigitalOcean."""
    data = _client(ctx).post("/sdk/dns/domains", {"domain": domain})
    click.echo(json.dumps(data, indent=2))


@dns_group.command("list-records")
@click.option("--domain", required=True, help="Domain to list records for.")
@click.option("--type", "record_type", help="Only records of this type (A, AAAA, CNAME, TXT...).")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API objects.")
@click.pass_context
def list_records(ctx, domain, record_type, as_json):
    """List DNS records for a domain, with their record IDs.

    The ID column matters: ``operationsdo do dns delete-record`` takes ``--record-id``, and
    ``operationsdo do dns configure`` only reconciles the FIRST A record per name and never
    touches AAAA — so cleaning up a zone that App Platform used means deleting
    specific records by id.
    """
    data = _client(ctx).get("/sdk/dns/records", params={"domain": domain})
    if not isinstance(data, list):
        click.echo(json.dumps(data, indent=2))
        return
    if record_type:
        wanted = record_type.upper()
        data = [r for r in data if str(r.get("type", "")).upper() == wanted]
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    if not data:
        click.echo("No matching records.")
        return
    click.echo(f"{'ID':12s}  {'TYPE':6s} {'NAME':30s} {'TTL':>6s}  DATA")
    for r in data:
        click.echo(
            f"{str(r.get('id', '-')):12s}  {r.get('type','?'):6s} "
            f"{r.get('name','@'):30s} {str(r.get('ttl','-')):>6s}  {r.get('data','')}"
        )


@dns_group.command("create-record")
@click.option("--domain", required=True)
@click.option("--type", "record_type", required=True, help="Record type (A, AAAA, CNAME, etc.)")
@click.option("--name", required=True, help="Record name (@ for root).")
@click.option("--data", "record_data", required=True, help="Record value (IP, hostname, etc.)")
@click.option("--ttl", default=300, type=int, help="TTL in seconds.")
@click.option("--priority", default=None, type=int, help="Priority (for MX/SRV).")
@click.option("--group", "record_group", default=None, help="operations.do record group label.")
@click.pass_context
def create_record(ctx, domain, record_type, name, record_data, ttl, priority, record_group):
    """Create a DNS record (idempotent).

    If a record with the same (type, name) already exists in <domain>:
      - without --group: leaves it alone and exits with status "exists".
      - with --group:    deletes the existing match(es) and creates a new
                         record carrying the supplied group (overwrite).

    Never appends a duplicate.
    """
    client = _client(ctx)

    existing = client.get("/sdk/dns/records", params={"domain": domain}) or []
    if not isinstance(existing, list):
        existing = []
    matches = [
        r for r in existing
        if r.get("type") == record_type and r.get("name") == name
    ]

    if matches and record_group is None:
        click.echo(json.dumps({
            "status": "exists",
            "message": (
                f"{record_type} {name}.{domain} already exists; "
                "skipping (pass --group to overwrite)."
            ),
            "records": matches,
        }, indent=2))
        return

    for rec in matches:
        client.delete(
            "/sdk/dns/records",
            {"domain": domain, "record_id": rec["id"]},
        )

    body = {
        "domain": domain,
        "type": record_type,
        "name": name,
        "data": record_data,
        "ttl": ttl,
    }
    if priority is not None:
        body["priority"] = priority
    if record_group is not None:
        body["group"] = record_group
    data = client.post("/sdk/dns/records", body)
    click.echo(json.dumps(data, indent=2))


@dns_group.command("google-site-verification")
@click.argument("value")
@click.option("--domain", default=None, help="Domain name (defaults to ROOT_DOMAIN from config).")
@click.pass_context
def google_site_verification(ctx, value, domain):
    """Add a Google site verification TXT record.

    Usage: operationsdo do dns google-site-verification google-site-verification=XXXXX --domain example.com

    Checks for existing verification TXT records and prompts to overwrite.
    """
    if not domain:
        domain = ctx.obj["config"].get("ROOT_DOMAIN", "")
    if not domain:
        raise click.UsageError("--domain required (or set ROOT_DOMAIN in config)")

    client = _client(ctx)

    # Check for existing google-site-verification TXT records
    records = client.get("/sdk/dns/records", params={"domain": domain})
    if isinstance(records, list):
        existing = [
            r for r in records
            if r.get("type") == "TXT"
            and r.get("name") == "@"
            and str(r.get("data", "")).startswith("google-site-verification=")
        ]
        for rec in existing:
            if rec["data"] == value:
                click.echo(f"Record already exists (id={rec['id']}), nothing to do.")
                return
            if click.confirm(
                f"Existing verification TXT found: {rec['data']}\n"
                f"  Replace with: {value}?"
            ):
                client.delete("/sdk/dns/records", {"domain": domain, "record_id": rec["id"]})
                click.echo(f"Deleted old record (id={rec['id']})")
            else:
                click.echo("Aborted.")
                return

    data = client.post("/sdk/dns/records", {
        "domain": domain,
        "type": "TXT",
        "name": "@",
        "data": value,
        "ttl": 300,
    })
    click.echo(json.dumps(data, indent=2))


@dns_group.command("configure")
@click.option(
    "--fix-wrong",
    is_flag=True,
    help="Replace A records that point to a different IP than DROPLET_IP.",
)
@click.option("--domain", default=None, help="Domain (defaults to ROOT_DOMAIN from config).")
@click.pass_context
def configure_dns(ctx, fix_wrong, domain):
    """Fetch DNS records, verify Caddy A records, create any that are missing.

    Reads ROOT_DOMAIN, DROPLET_IP, and ROUTING_MODE from .operationsdorc:

    \b
    - subdomain (default): A @ and A api → DROPLET_IP (Caddy: languagefa.st + api.languagefa.st)
    - path: A @ only → DROPLET_IP

    Idempotent: existing correct records are left unchanged. Missing records are created.
    Use --fix-wrong to replace records pointing at the wrong IP.
    """
    config = ctx.obj["config"]
    dry_run = ctx.obj.get("dry_run", False)
    domain = (domain or config.get("ROOT_DOMAIN", "")).strip()
    if not domain:
        raise click.UsageError("--domain required (or set ROOT_DOMAIN in config)")

    expected = expected_caddy_a_records(config)
    if not expected:
        raise click.UsageError("Set ROOT_DOMAIN and DROPLET_IP in .operationsdorc [production]")

    client = _client(ctx)
    droplet_ip = config.get("DROPLET_IP", "")
    routing = format_caddy_routing_summary(config)

    click.echo(f"Caddy routing: {routing}")
    click.echo(f"Droplet IP: {droplet_ip}")
    click.echo(f"Fetching DNS records for {domain}...")

    existing = fetch_domain_records(client, domain)
    issues = verify_caddy_records(existing, expected)

    if not issues:
        click.echo("All required A records exist and match DROPLET_IP.")
        return

    for issue in issues:
        if issue.kind == "missing":
            click.echo(f"  missing: A {issue.name} → {issue.expected} ({issue.host})")
        else:
            click.echo(
                f"  wrong:   A {issue.name} → {issue.actual} "
                f"(expected {issue.expected} for {issue.host})"
            )

    actions = ensure_caddy_records(
        client,
        domain,
        expected,
        dry_run=dry_run,
        fix_wrong=fix_wrong,
    )
    if not actions:
        if any(i.kind == "wrong_ip" for i in issues) and not fix_wrong:
            click.echo("Wrong IP records found. Re-run with --fix-wrong to replace them.")
            raise SystemExit(1)
        click.echo("No changes made.")
        return

    for action in actions:
        click.echo(f"  {action}")

    if dry_run:
        click.echo("Dry run — no records changed.")
        return

    existing = fetch_domain_records(client, domain)
    remaining = verify_caddy_records(existing, expected)
    if remaining:
        click.echo("Some issues remain after configure:", err=True)
        for issue in remaining:
            click.echo(f"  {issue.kind}: A {issue.name}", err=True)
        raise SystemExit(1)

    click.echo("DNS configured for Caddy.")


@dns_group.command("verify")
@click.option("--domain", default=None, help="Domain (defaults to ROOT_DOMAIN from config).")
@click.pass_context
def verify_dns(ctx, domain):
    """Fetch DNS records and verify Caddy A records match DROPLET_IP (no changes)."""
    config = ctx.obj["config"]
    domain = (domain or config.get("ROOT_DOMAIN", "")).strip()
    if not domain:
        raise click.UsageError("--domain required (or set ROOT_DOMAIN in config)")

    expected = expected_caddy_a_records(config)
    if not expected:
        raise click.UsageError("Set ROOT_DOMAIN and DROPLET_IP in .operationsdorc")

    client = _client(ctx)
    click.echo(f"Caddy routing: {format_caddy_routing_summary(config)}")
    click.echo(f"Droplet IP: {config.get('DROPLET_IP', '')}")

    existing = fetch_domain_records(client, domain)
    issues = verify_caddy_records(existing, expected)

    if not issues:
        click.echo("OK — all required A records match DROPLET_IP.")
        return

    for issue in issues:
        if issue.kind == "missing":
            click.echo(f"MISSING: A {issue.name} → {issue.expected} ({issue.host})")
        else:
            click.echo(
                f"WRONG:   A {issue.name} → {issue.actual} "
                f"(expected {issue.expected} for {issue.host})"
            )
    click.echo("Run: operationsdo do dns configure")
    raise SystemExit(1)


@dns_group.command("delete-record")
@click.option("--domain", required=True)
@click.option("--record-id", required=True, type=int, help="DO record ID to delete.")
@click.pass_context
def delete_record(ctx, domain, record_id):
    """Delete a DNS record."""
    data = _client(ctx).delete("/sdk/dns/records", {"domain": domain, "record_id": record_id})
    click.echo(json.dumps(data, indent=2))


# Record types DigitalOcean recreates by itself when a domain is (re)added.
# Restoring them would either fail or duplicate the zone's apex delegation.
_ZONE_MANAGED_TYPES = frozenset({"SOA", "NS"})


@dns_group.command("recreate-domain")
@click.option("--domain", required=True, help="Zone to tear down and rebuild.")
@click.option("--backup", type=click.Path(dir_okay=False, writable=True),
              help="Where to write every record first. Defaults to <domain>.records.json.")
@click.option("--keep", multiple=True,
              help="Record types to restore (repeatable). Default: everything except SOA/NS.")
@click.option("--drop-data", multiple=True,
              help="Skip restoring any record whose data contains this substring (repeatable). "
                   "This is how App Platform's leftover A/AAAA records get dropped.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def recreate_domain(ctx, domain, backup, keep, drop_data, yes):
    """Rebuild a zone from scratch — the escape hatch for App-Platform-locked records.

    When a DigitalOcean App has ever claimed a domain, its A/AAAA records are
    flagged as app-managed. DigitalOcean then refuses BOTH update and delete::

        422 record is managed by an App on this account and cannot be updated
        422 Record is managed by an App on this account, and cannot be deleted

    Removing the domain from the app spec (``operationsdo do apps release-domain``) is
    supposed to release them, and the app stops serving the domain immediately —
    but the record→app association can persist server-side long afterwards, which
    leaves the zone frozen: the old records cannot be repointed at the droplet and
    the new ones cannot replace them. The domain is already dark at that point,
    because the app has stopped answering for it.

    Deleting the ZONE clears the association, because the records cease to exist.
    This command does that safely and in one step:

      1. read and back up every record (nothing is destroyed unbacked-up)
      2. delete the domain
      3. re-add it — DigitalOcean recreates SOA + NS itself
      4. restore every other record, minus anything matched by --drop-data

    The gap is seconds and the registrar's NS delegation is untouched, so this is
    far less destructive than deleting the App Platform app just to free a record —
    which would also take away the rollback target.

    Typical use during a droplet migration::

        operationsdo -c <rc> -t production dns recreate-domain --domain example.com \\
            --drop-data 162.159. --drop-data 2a06:98c1
    """
    # DigitalOcean v2 directly, not the operations.do SDK: the SDK has no
    # domain-delete endpoint, and DO is the authority for the app-managed flag
    # this command exists to clear. Same client `operationsdo do apps` and `operationsdo do databases` use.
    from operations.do_client import client_from_ctx

    client = client_from_ctx(ctx)
    dry_run = ctx.obj.get("dry_run", False)

    records = client.paginate(f"/domains/{domain}/records", "domain_records")
    if not isinstance(records, list):
        raise click.ClickException(f"Could not read records for {domain}: {records}")

    backup_path = Path(backup) if backup else Path(f"{domain}.records.json")
    backup_path.write_text(json.dumps(records, indent=2), encoding="utf-8")
    click.echo(f"Backed up {len(records)} record(s) -> {backup_path}")

    wanted_types = {t.upper() for t in keep} if keep else None

    def _restorable(rec):
        rtype = str(rec.get("type", "")).upper()
        if rtype in _ZONE_MANAGED_TYPES:
            return False
        if wanted_types is not None and rtype not in wanted_types:
            return False
        data = str(rec.get("data", ""))
        return not any(frag and frag in data for frag in drop_data)

    restore = [r for r in records if _restorable(r)]
    dropped = [r for r in records if str(r.get("type", "")).upper() not in _ZONE_MANAGED_TYPES
               and r not in restore]

    click.echo(f"\nWill RESTORE {len(restore)} record(s):")
    for r in restore:
        click.echo(f"  {r.get('type'):6} {r.get('name'):24} {r.get('data')}")
    if dropped:
        click.echo(f"\nWill DROP {len(dropped)} record(s):")
        for r in dropped:
            click.echo(f"  {r.get('type'):6} {r.get('name'):24} {r.get('data')}")
    click.echo("\nSOA/NS are not restored — DigitalOcean recreates them with the zone.")

    if dry_run:
        click.echo("\n[dry-run] would delete and rebuild the zone")
        return
    if not yes:
        click.confirm(
            f"\nDelete and rebuild the {domain} zone? It resolves NXDOMAIN for a few seconds.",
            abort=True,
        )

    click.echo(f"\nDeleting zone {domain}...")
    client.delete(f"/domains/{domain}")
    click.echo(f"Re-adding zone {domain}...")
    # No ip_address: that would have DigitalOcean invent an apex A record for us,
    # which is precisely the record we are here to control.
    client.post("/domains", {"name": domain})

    failures = []
    for r in restore:
        payload = {
            "type": r.get("type"),
            "name": r.get("name"),
            "data": r.get("data"),
            "ttl": r.get("ttl") or 300,
        }
        for optional in ("priority", "port", "weight", "flags", "tag"):
            if r.get(optional) is not None:
                payload[optional] = r[optional]
        try:
            client.post(f"/domains/{domain}/records", payload)
            click.echo(f"  restored {payload['type']} {payload['name']} -> {payload['data']}")
        except Exception as exc:  # noqa: BLE001 - report and continue; the backup is the safety net
            failures.append((payload, str(exc)))
            click.echo(f"  FAILED  {payload['type']} {payload['name']}: {exc}", err=True)

    if failures:
        raise click.ClickException(
            f"{len(failures)} record(s) could not be restored. The full pre-change zone is in "
            f"{backup_path} — restore them by hand before considering this done."
        )
    click.echo(f"\nZone {domain} rebuilt. Verify with: operationsdo do dns list-records --domain {domain}")
