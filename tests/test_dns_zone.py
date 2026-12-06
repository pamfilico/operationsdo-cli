import pytest

from operations.dns_logic import dns_zone, expected_caddy_a_records


def test_zone_apex_app_is_unchanged():
    recs = expected_caddy_a_records({"ROOT_DOMAIN": "pamfili.co", "DROPLET_IP": "1.2.3.4"})
    assert [(r.name, r.host) for r in recs] == [("@", "pamfili.co"), ("api", "api.pamfili.co")]
    assert dns_zone({"ROOT_DOMAIN": "pamfili.co"}) == "pamfili.co"


def test_subdomain_app_records_live_in_the_parent_zone():
    cfg = {"ROOT_DOMAIN": "shop.pamfili.co", "DNS_ZONE": "pamfili.co", "DROPLET_IP": "1.2.3.4",
           "EXTRA_SUBDOMAINS": "www"}
    recs = expected_caddy_a_records(cfg)
    assert [(r.name, r.host) for r in recs] == [
        ("shop", "shop.pamfili.co"),
        ("api.shop", "api.shop.pamfili.co"),
        ("www.shop", "www.shop.pamfili.co"),
    ]
    assert dns_zone(cfg) == "pamfili.co"


def test_root_domain_outside_the_zone_is_an_error():
    with pytest.raises(ValueError):
        expected_caddy_a_records({"ROOT_DOMAIN": "x.example.com", "DNS_ZONE": "pamfili.co", "DROPLET_IP": "1.2.3.4"})
