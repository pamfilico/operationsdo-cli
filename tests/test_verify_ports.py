"""`operationsdo droplet verify ports` — the Docker/ufw bypass.

`check_security` asks whether ufw is active. It was, throughout the incident this
check exists for: a killed CI job on the droplet's own runner left six test
containers behind for three days, publishing two Postgres, two Redis and four
MinIO ports to the public internet. ufw said 22/80/443. Every check was green.

Docker inserts its rules ahead of ufw's INPUT chain, so a published port is
reachable no matter what ufw reports. Nothing looked there until this.
"""

import pytest

from operations.commands import verify


class FakeConn:
    def __init__(self, ps_output):
        self.ps_output = ps_output

    def run(self, cmd, stream=False):
        if "docker ps" in cmd:
            return 0, self.ps_output, ""
        return 0, "", ""


def _ps(*rows):
    return "\n".join(f"{name}\t{ports}" for name, ports in rows)


def test_only_the_expected_ports_passes():
    conn = FakeConn(_ps(
        ("finsuite_caddy", "0.0.0.0:80->80/tcp, 0.0.0.0:443->443/tcp"),
        ("budgetapp_backend", ""),
    ))
    result = verify.check_ports({}, conn, None)
    assert result.passed


def test_a_leaked_database_port_is_caught():
    """The actual incident."""
    conn = FakeConn(_ps(
        ("finsuite_caddy", "0.0.0.0:443->443/tcp"),
        ("budgetapp_test_postgres", "0.0.0.0:15434->5432/tcp"),
        ("budgetapp_test_redis", "0.0.0.0:16379->6379/tcp"),
    ))
    result = verify.check_ports({}, conn, None)
    assert not result.passed
    assert "15434" in result.message and "16379" in result.message


def test_a_loopback_binding_is_not_a_finding():
    """127.0.0.1 is unreachable from outside, which is the fix the message asks
    for — it must not then be reported as a leak."""
    conn = FakeConn(_ps(
        ("budgetapp_test_postgres", "127.0.0.1:15434->5432/tcp"),
        ("budgetapp_test_minio", "127.0.0.1:19000->9000/tcp, 127.0.0.1:19001->9001/tcp"),
    ))
    assert verify.check_ports({}, conn, None).passed


def test_ipv6_wildcard_is_caught_too():
    conn = FakeConn(_ps(("leaky", "[::]:15434->5432/tcp")))
    assert not verify.check_ports({}, conn, None).passed


def test_a_deliberate_port_can_be_allowed_in_the_rc():
    conn = FakeConn(_ps(("metrics", "0.0.0.0:9090->9090/tcp")))
    assert not verify.check_ports({}, conn, None).passed
    assert verify.check_ports({"PUBLIC_PORTS": "9090"}, conn, None).passed
    assert verify.check_ports({"PUBLIC_PORTS": "8080, 9090"}, conn, None).passed


def test_it_skips_cleanly_in_dry_run():
    assert verify.check_ports({}, None, None).skipped


def test_ports_is_registered_as_a_check():
    assert verify.CHECKS["ports"] is verify.check_ports
