"""Shared DNS fetch / verify / configure logic for Caddy routing."""

from __future__ import annotations

from dataclasses import dataclass

from operations.api_client import OpsApiClient


@dataclass(frozen=True)
class ExpectedRecord:
    """An A record required for Caddy on the droplet."""

    record_type: str
    name: str
    data: str
    host: str
    ttl: int = 300


def parse_extra_subdomains(config: dict) -> list[str]:
    """Additional Caddy hostnames from ``EXTRA_SUBDOMAINS`` (comma/space separated).

    ``@`` and ``api`` cover the two-service shape almost every app has, but a stack
    can put a third service behind the same edge — docsapp serves its AI sidecar on
    ``ai.docufa.st`` because the browser calls it directly. Without this those names
    are invisible to ``configure``/``verify``/``preflight``: they get created once by
    hand, nothing ever checks them again, and a droplet move silently leaves them
    pointing at the old IP.

    Labels only (``ai``, not ``ai.example.com``); ``@``/``api`` are filtered out
    since they are always present.
    """
    raw = (config.get("EXTRA_SUBDOMAINS") or "").replace(",", " ")
    seen: list[str] = []
    for token in raw.split():
        label = token.strip().strip(".").lower()
        if not label or label in ("@", "api") or label in seen:
            continue
        seen.append(label)
    return seen


def dns_zone(config: dict) -> str:
    """The DigitalOcean zone the app's records live in: ``DNS_ZONE``, else ``ROOT_DOMAIN``.

    A subdomain app (``ROOT_DOMAIN=shop.pamfili.co``) lives inside its parent zone
    (``DNS_ZONE=pamfili.co``); its records are ``shop`` and ``api.shop`` there.
    """
    return (config.get("DNS_ZONE") or config.get("ROOT_DOMAIN") or "").strip().rstrip(".").lower()


def _zone_label(root_domain: str, zone: str, label: str) -> str:
    """``label`` relative to ROOT_DOMAIN ("@", "api", …) → the record name inside ``zone``."""
    root, zone = root_domain.rstrip(".").lower(), zone.rstrip(".").lower()
    if not zone or root == zone:
        return label
    if not root.endswith("." + zone):
        raise ValueError(f"ROOT_DOMAIN {root_domain} is not inside DNS_ZONE {zone}")
    sub = root[: -len(zone) - 1]
    return sub if label == "@" else f"{label}.{sub}"


def expected_caddy_a_records(config: dict) -> list[ExpectedRecord]:
    """Derive required A records from ROOT_DOMAIN, DROPLET_IP, ROUTING_MODE.

    Plus any ``EXTRA_SUBDOMAINS`` the stack serves from the same Caddy.
    """
    root_domain = config.get("ROOT_DOMAIN", "").strip()
    droplet_ip = config.get("DROPLET_IP", "").strip()
    if not root_domain or not droplet_ip:
        return []

    zone = dns_zone(config)
    routing_mode = config.get("ROUTING_MODE", "subdomain").lower()
    records = [
        ExpectedRecord("A", _zone_label(root_domain, zone, "@"), droplet_ip, root_domain),
    ]
    if routing_mode != "path":
        records.append(ExpectedRecord("A", _zone_label(root_domain, zone, "api"), droplet_ip, f"api.{root_domain}"))
    for label in parse_extra_subdomains(config):
        records.append(ExpectedRecord("A", _zone_label(root_domain, zone, label), droplet_ip, f"{label}.{root_domain}"))
    return records


def fetch_domain_records(client: OpsApiClient, domain: str) -> list[dict]:
    """Fetch all DNS records for a domain from operations.do."""
    data = client.get("/sdk/dns/records", params={"domain": domain})
    if isinstance(data, list):
        return data
    return []


def _find_a_record(records: list[dict], name: str) -> dict | None:
    for rec in records:
        if rec.get("type") == "A" and rec.get("name") == name:
            return rec
    return None


@dataclass
class DnsVerifyIssue:
    kind: str  # missing | wrong_ip
    name: str
    host: str
    expected: str
    actual: str = ""


def verify_caddy_records(existing: list[dict], expected: list[ExpectedRecord]) -> list[DnsVerifyIssue]:
    """Compare authoritative records to expected Caddy A records."""
    issues: list[DnsVerifyIssue] = []
    for want in expected:
        found = _find_a_record(existing, want.name)
        if not found:
            issues.append(
                DnsVerifyIssue("missing", want.name, want.host, want.data),
            )
            continue
        actual = str(found.get("data", "")).strip()
        if actual != want.data:
            issues.append(
                DnsVerifyIssue("wrong_ip", want.name, want.host, want.data, actual),
            )
    return issues


def ensure_caddy_records(
    client: OpsApiClient,
    domain: str,
    expected: list[ExpectedRecord],
    *,
    dry_run: bool = False,
    fix_wrong: bool = False,
    record_group: str = "ops-caddy",
) -> list[str]:
    """Create missing A records; optionally replace wrong IPs.

    Returns human-readable actions taken.
    """
    existing = fetch_domain_records(client, domain)
    issues = verify_caddy_records(existing, expected)
    actions: list[str] = []

    for issue in issues:
        want = next(e for e in expected if e.name == issue.name)

        if issue.kind == "wrong_ip":
            if not fix_wrong:
                continue
            current = _find_a_record(existing, want.name)
            action = f"replace A {want.name} {issue.actual} -> {want.data}"
            if dry_run:
                actions.append(f"[dry-run] {action}")
                continue
            if current:
                client.delete(
                    "/sdk/dns/records",
                    {"domain": domain, "record_id": current["id"]},
                )
            client.post(
                "/sdk/dns/records",
                {
                    "domain": domain,
                    "type": "A",
                    "name": want.name,
                    "data": want.data,
                    "ttl": want.ttl,
                    "group": record_group,
                },
            )
            actions.append(action)
            continue

        if issue.kind == "missing":
            action = f"create A {want.name} -> {want.data} ({want.host})"
            if dry_run:
                actions.append(f"[dry-run] {action}")
                continue
            client.post(
                "/sdk/dns/records",
                {
                    "domain": domain,
                    "type": "A",
                    "name": want.name,
                    "data": want.data,
                    "ttl": want.ttl,
                    "group": record_group,
                },
            )
            actions.append(action)

    return actions


def format_caddy_routing_summary(config: dict) -> str:
    """Short summary of Caddy hosts for messages."""
    root = config.get("ROOT_DOMAIN", "")
    mode = config.get("ROUTING_MODE", "subdomain").lower()
    extra = [f"{label}.{root}" for label in parse_extra_subdomains(config)]
    if mode == "path":
        hosts = [f"{root} (path-based API)"] + extra
    else:
        hosts = [root, f"api.{root}"] + extra
    return ", ".join(hosts)
