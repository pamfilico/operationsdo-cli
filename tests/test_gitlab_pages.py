"""`operationsdo gitlab pages` / `pages storybook` — what they send through operations.do's GitLab proxy.

`requests.request` is replaced by a recorder. Proxy answers are GitLab's own JSON (no envelope);
the pipeline call goes to operations.do's own endpoint (with the envelope), like `pipelines run`.
"""

from __future__ import annotations

import json

import pytest

from sdk_http import route_sdk_http
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import gitlab_pages as pages

RC = """[DEFAULT]
OPERATIONS_API_URL=http://localhost:7010
OPERATIONS_API_KEY=ops_storybook_key
OPERATIONS_CLIENT_ID=storybook

[production]

[storybook]
branch = development
access = members
publish = shopapp

[storybook.apps]
shopapp = frontends/shopapp
rentapp = frontends/rentapp
"""

PROXY = "http://localhost:7010/api/v1/gitlab/clients/storybook/api/v4/projects/_"

#: The jobs list `manifest()` reads first: the last successful `pages` job on the branch.
PAGES_JOBS = [{"id": 500, "name": "build-x", "ref": "development"},
              {"id": 501, "name": "pages", "ref": "development"}]


class Raw:
    """GitLab's answer as the proxy forwards it."""

    def __init__(self, data, status=200):
        self.status_code = status
        self.content = b"" if data is None else json.dumps(data).encode()
        self.text = self.content.decode()

    def json(self):
        return json.loads(self.content)


class Envelope(Raw):
    """operations.do's own answer."""

    def __init__(self, data, status=200):
        super().__init__({"error": status >= 400, "ui_message": "", "data": data}, status)


@pytest.fixture
def recorder(monkeypatch):
    calls, replies = [], []

    def fake(method, url, headers=None, params=None, json=None, timeout=None):
        calls.append({"method": method, "url": url, "headers": headers, "params": params, "json": json})
        return replies.pop(0) if replies else Raw({})

    route_sdk_http(monkeypatch, fake)
    monkeypatch.setattr("time.sleep", lambda *_: None)
    return calls, replies


@pytest.fixture
def rc(tmp_path):
    path = tmp_path / "storybook.operationsdorc"
    path.write_text(RC)
    return str(path)


def run(rc, *args, dry_run=False):
    pre = ["-c", rc] + (["--dry-run"] if dry_run else [])
    return CliRunner().invoke(cli, [*pre, "gitlab", "pages", *args], catch_exceptions=False)


# ── pages ─────────────────────────────────────────────────────────────────────

def test_access_members_sets_private_through_the_proxy(rc, recorder):
    calls, replies = recorder
    replies.append(Raw({"pages_access_level": "private"}))
    result = run(rc, "access", "members")
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "PUT"
    assert calls[0]["url"] == PROXY
    assert calls[0]["json"] == {"pages_access_level": "private"}
    assert calls[0]["headers"]["X-API-Key"] == "ops_storybook_key"


def test_status_reads_project_pages_and_domains(rc, recorder):
    calls, replies = recorder
    replies += [Raw({"path_with_namespace": "examplesuite/examplesuite_monorepo", "visibility": "private",
                     "pages_access_level": "private"}),
                Raw({"url": "https://examplesuite.gitlab.io/examplesuite_monorepo", "deployments": []}),
                Raw([{"domain": "storybook.shop.example", "verified": True, "auto_ssl_enabled": True}])]
    result = run(rc, "status")
    assert result.exit_code == 0, result.output
    assert [c["url"] for c in calls] == [PROXY, f"{PROXY}/pages", f"{PROXY}/pages/domains"]
    assert "members" in result.output and "storybook.shop.example" in result.output


def test_status_before_the_first_publish(rc, recorder):
    _, replies = recorder
    replies += [Raw({"pages_access_level": "private"}), Raw({"message": "404 Not Found"}, 404), Raw([], 200)]
    result = run(rc, "status")
    assert result.exit_code == 0, result.output
    assert "not published yet" in result.output


def test_a_proxy_refusal_says_operations_do_needs_updating(rc, recorder):
    _, replies = recorder
    replies.append(Raw({"error": True, "ui_message": "The GitLab proxy does not forward PUT /projects/_: x"}, 403))
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "pages", "access", "members"])
    assert result.exit_code == 1
    assert "older than the Pages allowlist" in result.output


def test_domain_add_asks_for_auto_ssl_and_prints_dns(rc, recorder):
    calls, replies = recorder
    replies += [Raw({"message": "404 Not Found"}, 404),                       # not there yet
                Raw({"domain": "storybook.shop.example", "verification_code": "abc123"}, 201),
                Raw({"namespace": {"full_path": "examplesuite"}})]
    result = run(rc, "domain", "add", "storybook.shop.example")
    assert result.exit_code == 0, result.output
    assert (calls[0]["method"], calls[0]["url"]) == ("GET", f"{PROXY}/pages/domains/storybook.shop.example")
    assert (calls[1]["method"], calls[1]["url"]) == ("POST", f"{PROXY}/pages/domains")
    assert calls[1]["json"] == {"domain": "storybook.shop.example", "auto_ssl_enabled": True}
    assert "storybook.shop.example  CNAME  examplesuite.gitlab.io." in result.output
    # the VALUE GitLab looks for is prefixed — the API returns the bare code
    assert ("_gitlab-pages-verification-code.storybook.shop.example  TXT  "
            "gitlab-pages-verification-code=abc123") in result.output
    assert "domain verify storybook.shop.example" in result.output


def test_domain_add_for_an_existing_domain_does_not_post_again(rc, recorder):
    calls, replies = recorder
    replies += [Raw({"domain": "storybook.shop.example", "verification_code": "abc123", "verified": False}),
                Raw({"namespace": {"full_path": "examplesuite"}})]
    result = run(rc, "domain", "add", "storybook.shop.example")
    assert result.exit_code == 0, result.output
    assert [c["method"] for c in calls] == ["GET", "GET"]
    assert "already there" in result.output


def test_domain_verify_asks_gitlab_now(rc, recorder):
    calls, replies = recorder
    replies.append(Raw({"domain": "storybook.shop.example", "verified": True,
                        "enabled_until": "2026-12-28T10:00:00Z", "auto_ssl_enabled": True,
                        "certificate": {"subject": "/CN=storybook.shop.example", "expired": False}}))
    result = run(rc, "domain", "verify", "storybook.shop.example")
    assert result.exit_code == 0, result.output
    assert (calls[0]["method"], calls[0]["url"]) == ("PUT", f"{PROXY}/pages/domains/storybook.shop.example/verify")
    assert "verified until 2026-12-28" in result.output and "certificate ok" in result.output


def test_domain_verify_unverified_prints_the_records_and_fails(rc, recorder):
    _, replies = recorder
    replies += [Raw({"domain": "storybook.shop.example", "verified": False, "verification_code": "abc123"}),
                Raw({"namespace": {"full_path": "examplesuite"}})]
    result = run(rc, "domain", "verify", "storybook.shop.example")
    assert result.exit_code == 1
    assert "NOT verified" in result.output
    assert "gitlab-pages-verification-code=abc123" in result.output


def test_domain_list_shows_verification_and_certificate(rc, recorder):
    _, replies = recorder
    replies.append(Raw([
        {"domain": "a.shop.example", "verified": True, "enabled_until": "2026-12-28T00:00:00Z",
         "auto_ssl_enabled": True, "certificate": {"expired": False}},
        {"domain": "b.shop.example", "verified": False, "auto_ssl_enabled": True},
    ]))
    result = run(rc, "domain", "list")
    assert result.exit_code == 0, result.output
    assert "a.shop.example  verified until 2026-12-28 · certificate ok" in result.output
    assert "b.shop.example  NOT verified" in result.output and "Let's Encrypt pending" in result.output


def test_domain_add_with_dns_creates_records_through_the_client_route_then_verifies(rc, recorder, monkeypatch):
    calls, replies = recorder
    monkeypatch.setattr("requests.head", lambda *a, **k: None)   # https already answers
    dns = "http://localhost:7010/api/v1/sdk/dns/clients/storybook/records"
    replies += [
        Raw({"message": "404 Not Found"}, 404),
        Raw({"domain": "storybook.shop.example", "verification_code": "abc123"}, 201),
        Raw({"namespace": {"full_path": "examplesuite"}}),
        Envelope({"records": []}),                                            # CNAME: none yet
        Envelope({"id": 1, "fqdn": "storybook.shop.example", "data": "examplesuite.gitlab.io."}, 201),
        Envelope({"records": []}),                                            # TXT: none yet
        Envelope({"id": 2, "fqdn": "_gitlab-pages-verification-code.storybook.shop.example",
                  "data": "gitlab-pages-verification-code=abc123"}, 201),
        Raw({"message": "Verification failed"}, 400),                         # TXT not seen yet
        Raw({"domain": "storybook.shop.example", "verified": True}),
    ]
    result = run(rc, "domain", "add", "storybook.shop.example", "--dns")
    assert result.exit_code == 0, result.output
    posts = [c for c in calls if c["method"] == "POST" and c["url"] == dns]
    assert [p["json"]["type"] for p in posts] == ["CNAME", "TXT"]
    assert posts[1]["json"]["data"] == "gitlab-pages-verification-code=abc123"
    assert all(c["headers"].get("X-API-Key") == "ops_storybook_key" for c in calls)
    assert [c["url"] for c in calls if c["method"] == "PUT"] == [f"{PROXY}/pages/domains/storybook.shop.example/verify"] * 2
    assert "verified storybook.shop.example" in result.output and "valid certificate" in result.output


def test_unpublish_asks_first(rc, recorder):
    calls, _ = recorder
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "pages", "unpublish"], input="n\n")
    assert result.exit_code == 1
    assert calls == []


# ── pages storybook ───────────────────────────────────────────────────────────

def test_publish_dry_run_sends_nothing(rc, recorder):
    calls, _ = recorder
    result = run(rc, "storybook", "publish", "shopapp", "rentapp", dry_run=True)
    assert result.exit_code == 0, result.output
    assert calls == []
    assert "STORYBOOK_DIRS=shopapp=frontends/shopapp rentapp=frontends/rentapp" in result.output


def test_publish_settles_access_then_starts_the_pipeline_and_reports(rc, recorder):
    calls, replies = recorder
    replies += [
        Raw({"pages_access_level": "enabled"}),                       # GET project
        Raw({"pages_access_level": "private"}),                       # PUT access
        Envelope({"action": "updated", "environment_scope": "*"}),   # STORYBOOK_DIRS
        Envelope({"id": 77, "ref": "development", "web_url": "https://gitlab.com/p/-/pipelines/77"}, 201),
        Envelope({"id": 77, "status": "success"}),                    # wait
        Raw(PAGES_JOBS),                                              # last pages job
        Raw({"pages_url": "https://examplesuite.gitlab.io/examplesuite_monorepo",
             "storybooks": {"shopapp": {"path": "shopapp/", "commit": "a1b2c3d", "built_at": "2026-10-17T14:02:00Z"}}}),
    ]
    result = run(rc, "storybook", "publish")                           # rc: publish = shopapp
    assert result.exit_code == 0, result.output
    assert calls[1]["json"] == {"pages_access_level": "private"}
    assert calls[2]["url"].endswith("/gitlab/clients/storybook/variables/STORYBOOK_DIRS")
    assert calls[2]["json"]["value"] == "shopapp=frontends/shopapp rentapp=frontends/rentapp"
    pipeline = calls[3]
    assert pipeline["url"] == "http://localhost:7010/api/v1/gitlab/clients/storybook/pipelines"
    assert pipeline["json"] == {"ref": "development", "variables": {
        "STORYBOOK_PAGES": "1", "STORYBOOK_APPS": "shopapp", "STORYBOOK_DIRS": "shopapp=frontends/shopapp"}}
    assert calls[5]["url"] == f"{PROXY}/jobs" and calls[5]["params"]["scope[]"] == "success"
    assert calls[6]["url"] == f"{PROXY}/jobs/501/artifacts/public/storybooks.json"
    assert "https://examplesuite.gitlab.io/examplesuite_monorepo/shopapp/" in result.output


def test_publish_refuses_unknown_apps_and_the_deploy_branch(rc, recorder, tmp_path):
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "pages", "storybook", "publish", "nope"])
    assert result.exit_code == 1 and "not in [storybook.apps]" in result.output
    master = tmp_path / "m.operationsdorc"
    master.write_text(RC.replace("branch = development", "branch = master"))
    result = CliRunner().invoke(cli, ["-c", str(master), "gitlab", "pages", "storybook", "publish", "shopapp"])
    assert result.exit_code == 1 and "deploy branch" in result.output


def test_list_shows_published_and_missing(rc, recorder):
    _, replies = recorder
    replies.append(Raw(PAGES_JOBS))
    replies.append(Raw({"pages_url": "https://x.gitlab.io/r",
                        "storybooks": {"shopapp": {"path": "shopapp/", "commit": "a1b2c3d",
                                                   "built_at": "2026-10-17T14:02:00Z"}}}))
    result = run(rc, "storybook", "list")
    assert result.exit_code == 0, result.output
    assert "https://x.gitlab.io/r/shopapp/" in result.output
    assert "rentapp" in result.output and "not published" in result.output


def test_list_before_the_first_publish(rc, recorder):
    _, replies = recorder
    replies += [Raw({"message": "404"}, 404), Raw({"message": "404"}, 404)]
    result = run(rc, "storybook", "list")
    assert result.exit_code == 0, result.output
    assert "(not published yet)" in result.output


def test_an_rc_without_storybook_apps_explains_itself(tmp_path, recorder):
    path = tmp_path / "x.operationsdorc"
    path.write_text("[DEFAULT]\nOPERATIONS_API_KEY=ops_k\nOPERATIONS_CLIENT_ID=c\n\n[production]\n")
    result = CliRunner().invoke(cli, ["-c", str(path), "gitlab", "pages", "storybook", "list"])
    assert result.exit_code == 1 and "[storybook.apps]" in result.output


def test_open_prints_the_app_address(rc, recorder):
    _, replies = recorder
    replies += [Raw(PAGES_JOBS), Raw({"pages_url": "https://x.gitlab.io/r/", "storybooks": {}})]
    result = run(rc, "storybook", "open", "rentapp")
    assert result.exit_code == 0, result.output
    assert result.output.strip().endswith("https://x.gitlab.io/r/rentapp/")


def test_sync_stores_the_dirs_as_a_raw_ci_variable(rc, recorder):
    calls, replies = recorder
    replies.append(Envelope({"action": "created", "environment_scope": "*"}))
    result = run(rc, "storybook", "sync")
    assert result.exit_code == 0, result.output
    assert calls[0]["method"] == "PUT"
    assert calls[0]["json"]["raw"] is True
    assert "STORYBOOK_DIRS created" in result.output


def test_publish_reports_a_storybook_that_did_not_build(rc, recorder):
    _, replies = recorder
    replies += [
        Raw({"pages_access_level": "private"}),
        Envelope({"action": "updated", "environment_scope": "*"}),
        Envelope({"id": 78, "ref": "development"}, 201),
        Envelope({"id": 78, "status": "success"}),
        Raw(PAGES_JOBS),
        Raw({"pages_url": "https://x.gitlab.io/r", "storybooks": {"shopapp": {"path": "shopapp/"}},
             "failed": {"rentapp": {"commit": "bad1234"}}}),
    ]
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "pages", "storybook", "publish", "--all"])
    assert result.exit_code == 1
    assert "✓ shopapp" in result.output
    assert "✗ rentapp" in result.output and "did not build" in result.output


def test_waiting_survives_a_gitlab_timeout(rc, recorder):
    _, replies = recorder
    replies += [
        Raw({"pages_access_level": "private"}),
        Envelope({"action": "updated", "environment_scope": "*"}),
        Envelope({"id": 79, "ref": "development"}, 201),
        Envelope(None, 502),                                    # ReadTimeout upstream
        Envelope({"id": 79, "status": "success"}),
        Raw(PAGES_JOBS),
        Raw({"pages_url": "https://x.gitlab.io/r", "storybooks": {"shopapp": {"path": "shopapp/"}}}),
    ]
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "pages", "storybook", "publish", "shopapp"])
    assert result.exit_code == 0, result.output
    assert "retrying" in result.output


def test_cancel_job_goes_through_the_proxy(rc, recorder):
    calls, replies = recorder
    replies.append(Raw({"id": 42, "status": "canceling", "name": "test-x"}))
    result = CliRunner().invoke(cli, ["-c", rc, "gitlab", "pipelines", "cancel-job", "42"],
                                catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert (calls[0]["method"], calls[0]["url"]) == ("POST", f"{PROXY}/jobs/42/cancel")
    assert "canceling" in result.output


def test_list_falls_back_to_the_ref_when_no_pages_job_is_listed(rc, recorder):
    calls, replies = recorder
    replies += [Raw([]), Raw({"pages_url": "https://x.gitlab.io/r", "storybooks": {}})]
    result = run(rc, "storybook", "list")
    assert result.exit_code == 0, result.output
    assert calls[1]["url"] == f"{PROXY}/jobs/artifacts/development/raw/public/storybooks.json"
    assert calls[1]["params"] == {"job": "pages"}
