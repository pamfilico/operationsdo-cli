"""`operationsdo do spaces cdn list|ensure` — a bucket behind the CDN on a custom domain, built by
operations.do.

Pins what the commands SEND (GET / POST /do/spaces/cdn with the bucket, domain, region, ttl), the
re-run while the certificate is pending, and what they print. No network: the SDK's HTTP goes to a
recorder.
"""

import json

from click.testing import CliRunner

from operations.cli import cli
from operations.commands import spaces
from sdk_http import route_sdk_http
from test_spaces_copy import CONFIG, FakeOps, _Resp


class Sequence(FakeOps):
    """Answers each call with the next (status, data) pair."""

    def __init__(self, answers):
        super().__init__(None)
        self.answers = list(answers)

    def __call__(self, method, url, headers=None, params=None, json=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json})
        status, data = self.answers.pop(0)
        body = ({"data": data, "error": False} if status < 400
                else {"error": True, "ui_message": data})
        return _Resp(status, body)


READY = {
    "status": "ready", "cdn_url": "https://media.example.com", "domain": "media.example.com",
    "certificate": {"id": "c-1", "state": "verified", "action": "created"},
    "endpoint": {"id": "e-1", "origin": "myapp-assets.fra1.digitaloceanspaces.com",
                 "custom_domain": "media.example.com", "action": "created"},
    "dns_record": {"type": "CNAME", "fqdn": "media.example.com",
                   "data": "myapp-assets.fra1.cdn.digitaloceanspaces.com", "action": "created"},
}
PENDING = {**READY, "status": "pending_certificate", "endpoint": None, "dns_record": None,
           "certificate": {"id": "c-1", "state": "pending", "action": "created"},
           "problem": "certificate c-1 is still pending; call ensure again"}


def _run(args, env=None):
    import tempfile
    from pathlib import Path

    folder = Path(tempfile.mkdtemp())
    rc = folder / ".operationsdorc"
    rc.write_text("[DEFAULT]\n" + "".join(f"{k}={v}\n" for k, v in CONFIG.items()))
    return CliRunner().invoke(cli, ["-c", str(rc), "do", "spaces", "cdn", *args],
                              env={"OPERATIONS_API_URL": None, "OPERATIONS_API_KEY": None,
                                   **(env or {})})


def test_ensure_posts_bucket_domain_region_ttl(monkeypatch):
    ops = FakeOps(READY)
    route_sdk_http(monkeypatch, ops)
    res = _run(["ensure", "myapp-assets", "--domain", "Media.Example.com.", "--ttl", "86400"])
    assert res.exit_code == 0, res.output
    assert len(ops.calls) == 1
    call = ops.calls[0]
    assert call["method"] == "POST" and call["url"] == "https://ops.example/api/v1/do/spaces/cdn"
    assert call["json"] == {"bucket": "myapp-assets", "domain": "media.example.com",
                            "region": "fra1", "ttl": 86400, "dry_run": False}
    assert call["headers"]["X-API-Key"] == "ops_rc_key"
    assert "https://media.example.com  (ready)" in res.stdout
    assert "CNAME media.example.com → myapp-assets.fra1.cdn.digitaloceanspaces.com" in res.stdout


def test_ensure_reruns_while_the_certificate_is_pending(monkeypatch):
    monkeypatch.setattr(spaces, "CDN_RETRY_SLEEP", 0)
    ops = Sequence([(202, PENDING), (202, PENDING), (200, READY)])
    route_sdk_http(monkeypatch, ops)
    res = _run(["ensure", "myapp-assets", "--domain", "media.example.com"])
    assert res.exit_code == 0, res.output
    assert len(ops.calls) == 3
    assert "still pending" in res.stderr and "(ready)" in res.stdout


def test_ensure_gives_up_after_wait_and_exits_non_zero(monkeypatch):
    ops = Sequence([(202, PENDING)])
    route_sdk_http(monkeypatch, ops)
    res = _run(["ensure", "myapp-assets", "--domain", "media.example.com", "--wait", "0"])
    assert res.exit_code == 1
    assert len(ops.calls) == 1 and "call ensure again" in res.stderr


def test_ensure_json_and_dry_run(monkeypatch):
    plan = {**READY, "status": "dry_run"}
    ops = FakeOps(plan)
    route_sdk_http(monkeypatch, ops)
    res = _run(["ensure", "myapp-assets", "--domain", "media.example.com", "--dry-run", "--json",
                "--region", "ams3"])
    assert res.exit_code == 0, res.output
    assert json.loads(res.stdout) == plan
    assert ops.calls[0]["json"]["dry_run"] is True and ops.calls[0]["json"]["region"] == "ams3"


def test_ensure_conflict_is_a_clean_error(monkeypatch):
    route_sdk_http(monkeypatch, FakeOps("media.example.com already has A record(s)", 409))
    res = _run(["ensure", "myapp-assets", "--domain", "media.example.com"])
    assert res.exit_code != 0 and "already has A record" in res.output


def test_ensure_refuses_a_ttl_the_cdn_does_not_accept(monkeypatch):
    res = _run(["ensure", "myapp-assets", "--domain", "media.example.com", "--ttl", "1234"])
    assert res.exit_code == 2


def test_environment_and_api_url_pick_the_operations_do(monkeypatch):
    ops = FakeOps(READY)
    route_sdk_http(monkeypatch, ops)
    _run(["ensure", "myapp-assets", "--domain", "media.example.com", "--api-url",
          "http://localhost:7010"], env={"OPERATIONS_API_KEY": "ops_env_key"})
    assert ops.calls[0]["url"] == "http://localhost:7010/api/v1/do/spaces/cdn"
    assert ops.calls[0]["headers"]["X-API-Key"] == "ops_env_key"


def test_list_prints_a_table(monkeypatch):
    ops = FakeOps({"endpoints": [
        {"origin": "myapp-assets.fra1.digitaloceanspaces.com", "custom_domain": "media.example.com",
         "ttl": 3600, "certificate_id": "c-1", "certificate_state": "verified"},
        {"origin": "other.fra1.digitaloceanspaces.com", "custom_domain": None, "ttl": 600,
         "certificate_id": None},
    ]})
    route_sdk_http(monkeypatch, ops)
    res = _run(["list"])
    assert res.exit_code == 0, res.output
    assert ops.calls[0]["method"] == "GET"
    assert ops.calls[0]["url"] == "https://ops.example/api/v1/do/spaces/cdn"
    assert "media.example.com" in res.stdout and "verified (c-1)" in res.stdout
    assert "other.fra1.digitaloceanspaces.com" in res.stdout


def test_list_json_and_empty(monkeypatch):
    route_sdk_http(monkeypatch, FakeOps({"endpoints": []}))
    assert "No CDN endpoints." in _run(["list"]).stdout
    route_sdk_http(monkeypatch, FakeOps({"endpoints": []}))
    assert json.loads(_run(["list", "--json"]).stdout) == {"endpoints": []}
