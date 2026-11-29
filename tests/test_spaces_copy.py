"""`operationsdo do spaces copy` — a server-side copy between buckets, run by operations.do.

Pins what the command SENDS (one POST to /do/spaces/copy with the parsed buckets and prefixes, the
key it chose) and what it prints: a table or JSON on stdout, progress on stderr, a non-zero exit
when an object failed. No network: the SDK's HTTP goes to a recorder.
"""

import json

from click.testing import CliRunner

from operations.cli import cli
from operations.commands import spaces
from sdk_http import route_sdk_http


class FakeOps:
    def __init__(self, data, status=200):
        self.data, self.status, self.calls = data, status, []

    def __call__(self, method, url, headers=None, params=None, json=None, timeout=None):
        self.calls.append({"method": method, "url": url, "headers": headers, "json": json})
        body = ({"data": self.data, "error": False} if self.status < 400
                else {"error": True, "ui_message": self.data})
        return _Resp(self.status, body)


class _Resp:
    def __init__(self, status, body):
        self.status_code, self._body = status, body
        self.text = self.content = json.dumps(body)

    def json(self):
        return self._body


RESULT = {
    "copied": [{"source": "media/videos/en/a.webm", "key": "archive/v/en/a.webm", "size": 2048}],
    "skipped": [{"source": "media/videos/el/b.webm", "key": "archive/v/el/b.webm", "size": 10}],
    "failed": [], "bytes": 2048, "dry_run": False,
}
CONFIG = {"OPERATIONS_API_URL": "https://ops.example", "OPERATIONS_API_KEY": "ops_rc_key"}


def _run(args, config=None, env=None):
    import tempfile
    from pathlib import Path

    folder = Path(tempfile.mkdtemp())
    rc = folder / ".operationsdorc"
    rc.write_text("[DEFAULT]\n" + "".join(f"{k}={v}\n" for k, v in (config or CONFIG).items()))
    return CliRunner().invoke(cli, ["-c", str(rc), "do", "spaces", "copy", *args],
                              env={"OPERATIONS_API_URL": None, "OPERATIONS_API_KEY": None,
                                   **(env or {})})


def test_bucket_and_prefix_parsing():
    assert spaces._bucket_and_prefix("media") == ("media", "")
    assert spaces._bucket_and_prefix("media/videos") == ("media", "videos/")
    assert spaces._bucket_and_prefix("media/videos/en/") == ("media", "videos/en/")
    assert spaces._bucket_and_prefix("/media/") == ("media", "")


def test_copy_posts_one_request_with_the_parsed_buckets(monkeypatch):
    ops = FakeOps(RESULT)
    route_sdk_http(monkeypatch, ops)
    res = _run(["media/videos", "archive/v/", "--acl", "public-read"])
    assert res.exit_code == 0, res.output
    assert len(ops.calls) == 1
    call = ops.calls[0]
    assert call["method"] == "POST" and call["url"] == "https://ops.example/api/v1/do/spaces/copy"
    assert call["json"] == {
        "source_bucket": "media", "source_prefix": "videos/", "destination_bucket": "archive",
        "destination_prefix": "v/", "region": "fra1", "acl": "public-read", "overwrite": False,
        "dry_run": False}
    assert call["headers"]["X-API-Key"] == "ops_rc_key"
    assert "copied" in res.stdout and "archive/v/en/a.webm" in res.stdout
    assert "skipped" in res.stdout and "2.0 KB" in res.stdout


def test_json_on_stdout_progress_on_stderr(monkeypatch):
    ops = FakeOps(RESULT)
    route_sdk_http(monkeypatch, ops)
    res = _run(["media/videos", "archive/v", "--json", "--dry-run", "--overwrite"])
    assert res.exit_code == 0
    assert json.loads(res.stdout) == RESULT          # nothing else on stdout
    assert ops.calls[0]["json"]["dry_run"] is True
    assert ops.calls[0]["json"]["overwrite"] is True


def test_environment_beats_the_rc_and_api_url_beats_both(monkeypatch):
    ops = FakeOps(RESULT)
    route_sdk_http(monkeypatch, ops)
    env = {"OPERATIONS_API_URL": "http://localhost:7010", "OPERATIONS_API_KEY": "ops_env_key"}
    _run(["a-bucket", "b-bucket"], env=env)
    assert ops.calls[0]["url"] == "http://localhost:7010/api/v1/do/spaces/copy"
    assert ops.calls[0]["headers"]["X-API-Key"] == "ops_env_key"
    _run(["a-bucket", "b-bucket", "--api-url", "http://127.0.0.1:7011"], env=env)
    assert ops.calls[1]["url"] == "http://127.0.0.1:7011/api/v1/do/spaces/copy"


def test_a_failed_object_exits_non_zero(monkeypatch):
    failed = {**RESULT, "failed": [{"source": "x", "key": "y", "size": 1, "error": "AccessDenied"}]}
    route_sdk_http(monkeypatch, FakeOps(failed))
    res = _run(["a-bucket/x", "b-bucket"])
    assert res.exit_code == 1
    assert "FAILED" in res.stdout and "AccessDenied" in res.stdout


def test_a_refusal_is_a_clean_error(monkeypatch):
    route_sdk_http(monkeypatch, FakeOps("cross-region copy (fra1 → ams3) is not supported", 400))
    res = _run(["a-bucket", "b-bucket"])
    assert res.exit_code != 0
    assert "cross-region" in res.output


def test_no_key_anywhere_is_a_usage_error(monkeypatch):
    res = _run(["a-bucket", "b-bucket"], config={"X": "1"})
    assert res.exit_code == 2
    assert "OPERATIONS_API_KEY" in res.output


def test_keys_and_keys_from_are_sent_relative_to_the_source_prefix(monkeypatch, tmp_path):
    ops = FakeOps({**RESULT, "missing": ["en/gone.webm"]})
    route_sdk_http(monkeypatch, ops)
    listing = tmp_path / "keys.txt"
    listing.write_text("# current renders\n"
                       "https://media.fra1.digitaloceanspaces.com/videos/en/a.webm\n"
                       "videos/el/b.webm\n\n")
    res = _run(["media/videos", "archive/v", "--key", "/en/gone.webm",
                "--keys-from", str(listing)])
    assert res.exit_code == 0, res.output
    assert ops.calls[0]["json"]["keys"] == ["el/b.webm", "en/a.webm", "en/gone.webm"]
    assert "not under the source prefix: en/gone.webm" in res.stderr


def test_without_keys_none_are_sent(monkeypatch):
    ops = FakeOps(RESULT)
    route_sdk_http(monkeypatch, ops)
    _run(["media/videos", "archive/v"])
    assert "keys" not in ops.calls[0]["json"]
