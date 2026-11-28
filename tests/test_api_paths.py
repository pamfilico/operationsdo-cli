"""Domain-first URLs with a legacy fallback.

The ops backend mounts each domain twice — the legacy URL it always had, and a
domain-prefixed twin. The CLI asks for the twin because it names the owner, and
falls back on 404 because a CLI is installed independently of the backend it
talks to: `pip install` from git, on a runner, months apart. A new CLI WILL meet
an older backend.
"""

import pytest

from operations.api_paths import FALLBACKS, candidates


def test_a_domain_path_tries_the_twin_then_the_legacy_url():
    assert candidates("/do/crypto/audit") == [
        "/do/crypto/audit", "/user/clients/keys/audit"]


def test_the_query_string_survives_the_rewrite():
    """?verify=1 changes what the endpoint DOES; dropping it on fallback would
    silently downgrade an audit that was asked to decrypt a sample."""
    assert candidates("/do/crypto/audit?verify=1") == [
        "/do/crypto/audit?verify=1", "/user/clients/keys/audit?verify=1"]


def test_an_unmapped_path_is_left_alone():
    assert candidates("/user/clients") == ["/user/clients"]


@pytest.mark.parametrize("domain_path,legacy", sorted(FALLBACKS.items()))
def test_every_mapping_is_domain_to_legacy_not_the_reverse(domain_path, legacy):
    """The map must point FROM the new URL TO the old one. Inverted, the CLI
    would ask for the legacy URL first and the twin would never be exercised."""
    assert domain_path.startswith("/do/")
    assert not legacy.startswith("/do/")
