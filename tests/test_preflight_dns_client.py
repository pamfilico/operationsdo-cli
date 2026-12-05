"""Preflight's DNS check goes through the same client as the `dns` commands (client routes for an rc
with OPERATIONS_CLIENT_ID), not always the account route."""
from unittest import mock

from operations.commands import preflight


def _rc(**extra):
    rc = {"DROPLET_IP": "203.0.113.7", "ROOT_DOMAIN": "example.test", "OPERATIONS_API_KEY": "k" * 20,
          "OPERATIONS_API_URL": "https://api.example.test"}
    rc.update(extra)
    return rc


def test_uses_dns_client_with_client_id():
    fake = mock.Mock()
    fake.get.return_value = [{"type": "A", "name": "@", "data": "203.0.113.7", "id": 1},
                             {"type": "A", "name": "api", "data": "203.0.113.7", "id": 2}]
    with mock.patch("operations.commands.dns._DnsClient", return_value=fake) as cls, \
         mock.patch.object(preflight, "expected_caddy_a_records", return_value=[]):
        preflight.check_dns_authoritative(_rc(OPERATIONS_CLIENT_ID="an app"))
    cls.assert_called_once()
    assert cls.call_args.args[0]["OPERATIONS_CLIENT_ID"] == "an app"


def test_records_fetched_through_dns_client_get():
    fake = mock.Mock()
    fake.get.return_value = []
    exp = [mock.Mock(name="@", data="203.0.113.7", host="example.test", ttl=300)]
    with mock.patch("operations.commands.dns._DnsClient", return_value=fake), \
         mock.patch.object(preflight, "expected_caddy_a_records", return_value=exp), \
         mock.patch.object(preflight, "verify_caddy_records", return_value=[]), \
         mock.patch.object(preflight, "format_caddy_routing_summary", return_value="example.test"):
        res = preflight.check_dns_authoritative(_rc(OPERATIONS_CLIENT_ID="an app"))
    fake.get.assert_called_once_with("/sdk/dns/records", params={"domain": "example.test"})
    assert res.passed and not res.skipped and "DNS authoritative" in res.name


def test_skips_without_key():
    res = preflight.check_dns_authoritative(_rc(OPERATIONS_API_KEY=""))
    assert res.skipped and "not configured" in res.message
