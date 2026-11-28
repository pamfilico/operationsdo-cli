"""Tests for Caddy A-record derivation (operations.dns_logic)."""

from operations.dns_logic import (
    expected_caddy_a_records,
    format_caddy_routing_summary,
    parse_extra_subdomains,
)

BASE = {"ROOT_DOMAIN": "docufa.st", "DROPLET_IP": "10.0.0.1"}


def _names(config):
    return [r.name for r in expected_caddy_a_records(config)]


def test_subdomain_mode_is_unchanged_without_extras():
    """Back-compat: every existing rc has no EXTRA_SUBDOMAINS and must behave as before."""
    assert _names(BASE) == ["@", "api"]
    assert format_caddy_routing_summary(BASE) == "docufa.st, api.docufa.st"


def test_path_mode_is_unchanged_without_extras():
    assert _names({**BASE, "ROUTING_MODE": "path"}) == ["@"]


def test_extra_subdomains_become_expected_records():
    config = {**BASE, "EXTRA_SUBDOMAINS": "ai"}
    records = expected_caddy_a_records(config)
    assert [r.name for r in records] == ["@", "api", "ai"]
    ai = records[-1]
    assert ai.host == "ai.docufa.st"
    assert ai.data == "10.0.0.1"


def test_extra_subdomains_apply_in_path_mode_too():
    config = {**BASE, "ROUTING_MODE": "path", "EXTRA_SUBDOMAINS": "ai"}
    assert _names(config) == ["@", "ai"]


def test_extras_accept_commas_and_whitespace_and_dedupe():
    assert parse_extra_subdomains({"EXTRA_SUBDOMAINS": "ai, cdn  ai"}) == ["ai", "cdn"]


def test_extras_ignore_the_always_present_names():
    """`@` and `api` are already derived; repeating them must not duplicate records."""
    assert parse_extra_subdomains({"EXTRA_SUBDOMAINS": "@ api ai"}) == ["ai"]


def test_extras_are_labels_not_fqdns_and_are_lowercased():
    assert parse_extra_subdomains({"EXTRA_SUBDOMAINS": "AI."}) == ["ai"]


def test_routing_summary_lists_extras():
    config = {**BASE, "EXTRA_SUBDOMAINS": "ai"}
    assert format_caddy_routing_summary(config) == "docufa.st, api.docufa.st, ai.docufa.st"


def test_no_records_without_domain_or_ip():
    assert expected_caddy_a_records({"EXTRA_SUBDOMAINS": "ai"}) == []
