"""Tests for `operationsdo do spaces`.

Weighted towards the two things that actually broke while building this: the
SigV4 canonical form (a wrong query string is a 403 that reads like a bad
secret) and the readiness probe, which must match what the key being probed is
allowed to do.
"""

import json

import click
import pytest
from click.testing import CliRunner

from operations.cli import cli
from operations.commands import spaces


class FakeResponse:
    def __init__(self, status_code=200, text="", headers=None):
        self.status_code = status_code
        self.text = text
        self.headers = headers or {}


LIST_BUCKETS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<ListAllMyBucketsResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">
  <Buckets>
    <Bucket><Name>operationsdo</Name><CreationDate>2026-09-05T16:48:19.000Z</CreationDate></Bucket>
    <Bucket><Name>leadsobjs</Name><CreationDate>2025-04-24T11:04:52.000Z</CreationDate></Bucket>
  </Buckets>
</ListAllMyBucketsResult>"""


def _objects_xml(keys, truncated=False, token=None):
    contents = "".join(
        f"<Contents><Key>{k}</Key><Size>{s}</Size>"
        f"<LastModified>2026-09-05T16:50:38.000Z</LastModified></Contents>"
        for k, s in keys
    )
    more = f"<NextContinuationToken>{token}</NextContinuationToken>" if token else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<IsTruncated>{'true' if truncated else 'false'}</IsTruncated>{contents}{more}"
        "</ListBucketResult>"
    )


# ── SigV4 canonical form ────────────────────────────────────────────────────


def test_query_is_sorted_and_encoded():
    """The signature covers this string byte for byte, so order is protocol."""
    assert spaces._canonical_query({"prefix": "a/b", "list-type": "2"}) == (
        "list-type=2&prefix=a%2Fb"
    )


def test_empty_query_signs_as_empty_string():
    assert spaces._canonical_query(None) == ""
    assert spaces._canonical_query({}) == ""


def test_none_valued_params_are_dropped():
    assert spaces._canonical_query({"a": "1", "b": None}) == "a=1"


def test_signing_is_deterministic_for_a_fixed_input():
    key = spaces._signing_key("secret", "20260905", "fra1", "s3")
    assert spaces._signing_key("secret", "20260905", "fra1", "s3") == key
    assert spaces._signing_key("secret", "20260905", "ams3", "s3") != key


def test_request_carries_the_payload_hash_and_signature(monkeypatch):
    captured = {}

    def fake_request(method, url, headers=None, timeout=None, stream=None):
        captured.update(method=method, url=url, headers=headers)
        return FakeResponse(200, LIST_BUCKETS_XML)

    monkeypatch.setattr(spaces.requests, "request", fake_request)
    spaces.s3_request("GET", "fra1", "/", "AK", "SK", query={"list-type": "2"})

    assert captured["url"] == "https://fra1.digitaloceanspaces.com/?list-type=2"
    assert captured["headers"]["x-amz-content-sha256"] == spaces.EMPTY_SHA256
    assert captured["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 Credential=AK/")
    assert "fra1/s3/aws4_request" in captured["headers"]["Authorization"]


# ── the readiness probe ─────────────────────────────────────────────────────


def test_scoped_key_is_probed_against_its_bucket_not_the_account(monkeypatch):
    """A bucket-scoped key may not ListBuckets.

    Probing "/" with one returns 403 forever, so the wait could only ever time
    out — which is exactly what happened the first time this ran for real.
    """
    seen = []

    def fake(method, region, path, ak, sk, timeout=60, query=None, stream=False):
        seen.append(path)
        return FakeResponse(403 if path == "/" else 200)

    monkeypatch.setattr(spaces, "s3_request", fake)
    spaces._wait_until_usable("fra1", "AK", "SK", bucket="operationsdo")
    assert seen == ["/operationsdo"]


def test_full_access_key_is_probed_against_the_account(monkeypatch):
    seen = []

    def fake(method, region, path, ak, sk, timeout=60, query=None, stream=False):
        seen.append(path)
        return FakeResponse(200)

    monkeypatch.setattr(spaces, "s3_request", fake)
    spaces._wait_until_usable("fra1", "AK", "SK")
    assert seen == ["/"]


def test_probe_retries_while_the_key_propagates(monkeypatch):
    attempts = {"n": 0}

    def fake(method, region, path, ak, sk, timeout=60, query=None, stream=False):
        attempts["n"] += 1
        return FakeResponse(200 if attempts["n"] >= 3 else 403)

    monkeypatch.setattr(spaces, "s3_request", fake)
    monkeypatch.setattr(spaces, "KEY_PROPAGATION_SLEEP", 0)
    spaces._wait_until_usable("fra1", "AK", "SK")
    assert attempts["n"] == 3


def test_probe_gives_up_with_a_useful_message(monkeypatch):
    monkeypatch.setattr(
        spaces, "s3_request",
        lambda *a, **k: FakeResponse(403),
    )
    monkeypatch.setattr(spaces, "KEY_PROPAGATION_SLEEP", 0)
    with pytest.raises(click.ClickException) as excinfo:
        spaces._wait_until_usable("fra1", "AK", "SK", bucket="operationsdo")
    assert "/operationsdo" in str(excinfo.value)


# ── credential resolution ───────────────────────────────────────────────────


def test_storage_keys_are_not_mistaken_for_spaces_keys():
    """STORAGE_* is an app's object storage, which is often a local MinIO.

    Handing MinIO's admin/password to DigitalOcean produces InvalidAccessKeyId,
    and the error points at the credential rather than at the fact that it is
    the wrong credential entirely.
    """
    assert "STORAGE_ACCESS_KEY" not in spaces.ACCESS_KEYS
    assert "STORAGE_SECRET_KEY" not in spaces.SECRET_KEYS


def test_spaces_names_are_recognised():
    config = {"SPACES_API_KEY": "AK", "SPACES_SECRET_KEY": "SK"}
    assert spaces._from_config(config, spaces.ACCESS_KEYS) == "AK"
    assert spaces._from_config(config, spaces.SECRET_KEYS) == "SK"


# ── the ephemeral admin key ─────────────────────────────────────────────────


class FakeClient:
    def __init__(self, keys=None):
        self.keys = list(keys or [])
        self.created = []
        self.deleted = []

    def paginate(self, path, key, params=None):
        return self.keys

    def post(self, path, body=None):
        self.created.append(body)
        return {"key": {"name": body["name"], "access_key": "DO801NEW",
                        "secret_key": "s3cret", "grants": body["grants"]}}

    def delete(self, path):
        self.deleted.append(path.rsplit("/", 1)[-1])
        return {}


def test_ephemeral_admin_key_is_deleted_on_the_way_out(monkeypatch):
    monkeypatch.setattr(spaces, "_wait_until_usable", lambda *a, **k: None)
    client = FakeClient()
    with spaces.EphemeralAdminKey(client, "fra1") as (access, secret):
        assert (access, secret) == ("DO801NEW", "s3cret")
    assert client.created[0]["grants"] == [{"bucket": "", "permission": "fullaccess"}]
    assert client.deleted == ["DO801NEW"]


def test_ephemeral_admin_key_is_deleted_even_when_the_body_raises(monkeypatch):
    monkeypatch.setattr(spaces, "_wait_until_usable", lambda *a, **k: None)
    client = FakeClient()
    with pytest.raises(RuntimeError):
        with spaces.EphemeralAdminKey(client, "fra1"):
            raise RuntimeError("bucket creation blew up")
    assert client.deleted == ["DO801NEW"], "a full-access key must not outlive its use"


def test_create_key_refuses_a_response_without_a_secret():
    class NoSecret(FakeClient):
        def post(self, path, body=None):
            return {"key": {"name": body["name"], "access_key": "DO801NEW"}}

    with pytest.raises(click.ClickException):
        spaces.create_key(NoSecret(), "x", [{"bucket": "b", "permission": "readwrite"}])


# ── listing and sizing ──────────────────────────────────────────────────────


def test_listing_follows_the_continuation_token(monkeypatch):
    """S3 caps a page at 1000 keys; ignoring the token under-reports the bucket."""
    pages = [
        _objects_xml([("a", 10)], truncated=True, token="TOK"),
        _objects_xml([("b", 20)]),
    ]

    def fake(method, region, path, ak, sk, timeout=60, query=None, stream=False):
        return FakeResponse(200, pages.pop(0))

    monkeypatch.setattr(spaces, "s3_request", fake)
    objects = spaces.list_objects("fra1", "bucket", "AK", "SK")
    assert [o["key"] for o in objects] == ["a", "b"]
    assert sum(o["size"] for o in objects) == 30


def test_listing_surfaces_an_access_denial(monkeypatch):
    monkeypatch.setattr(
        spaces, "s3_request",
        lambda *a, **k: FakeResponse(403, "<Error><Code>AccessDenied</Code>"
                                          "<Message>Access Denied.</Message></Error>"),
    )
    with pytest.raises(click.ClickException) as excinfo:
        spaces.list_objects("fra1", "someone-elses-bucket", "AK", "SK")
    assert "AccessDenied" in str(excinfo.value)


def test_size_groups_by_prefix_depth(monkeypatch):
    monkeypatch.setattr(
        spaces, "s3_request",
        lambda *a, **k: FakeResponse(200, _objects_xml([
            ("db-backups/one/a.gz", 100),
            ("db-backups/one/b.gz", 200),
            ("db-backups/two/c.gz", 50),
        ])),
    )
    result = CliRunner().invoke(cli, [
        "do", "spaces", "size", "operationsdo", "--region", "fra1", "--depth", "2",
        "--access-key", "AK", "--secret-key", "SK", "--json",
    ])
    assert result.exit_code == 0, result.output
    payload = json.loads(result.output)
    assert payload["objects"] == 3
    assert payload["bytes"] == 350
    top = payload["breakdown"][0]
    assert top["prefix"] == "db-backups/one" and top["bytes"] == 300


def test_human_sizes():
    assert spaces._human(0) == "0 B"
    assert spaces._human(1536) == "1.5 KB"
    assert spaces._human(75_700) == "73.9 KB"


# ── guardrails ──────────────────────────────────────────────────────────────


def test_create_rejects_an_unknown_region():
    result = CliRunner().invoke(cli, ["spaces", "create", "x", "--region", "mars1", "--yes"])
    assert result.exit_code != 0
    assert "mars1" in result.output


def test_key_create_forces_fullaccess_for_a_wildcard_grant(monkeypatch):
    client = FakeClient()
    monkeypatch.setattr(spaces, "client_from_ctx", lambda ctx: client)
    result = CliRunner().invoke(cli, [
        "spaces", "key-create", "--name", "everything", "--bucket", "*",
        "--permission", "read",
    ])
    assert result.exit_code == 0, result.output
    # An account-wide grant with "read" is not a thing DigitalOcean accepts;
    # sending it anyway would fail confusingly.
    assert client.created[0]["grants"] == [{"bucket": "", "permission": "fullaccess"}]


def test_key_delete_asks_before_revoking(monkeypatch):
    client = FakeClient(keys=[{
        "name": "operationsdo-key", "access_key": "DO801OLD",
        "grants": [{"bucket": "operationsdo", "permission": "readwrite"}],
    }])
    monkeypatch.setattr(spaces, "client_from_ctx", lambda ctx: client)
    result = CliRunner().invoke(cli, ["spaces", "key-delete", "DO801OLD"], input="n\n")
    assert result.exit_code != 0          # aborted
    assert client.deleted == []


def test_key_rotate_creates_before_revoking(monkeypatch):
    """Order matters: both keys work for a moment, neither never does."""
    client = FakeClient(keys=[{
        "name": "operationsdo-key", "access_key": "DO801OLD",
        "grants": [{"bucket": "operationsdo", "permission": "readwrite"}],
    }])
    monkeypatch.setattr(spaces, "client_from_ctx", lambda ctx: client)
    result = CliRunner().invoke(cli, [
        "spaces", "key-rotate", "--bucket", "operationsdo", "--yes", "--json",
    ])
    assert result.exit_code == 0, result.output
    assert client.created, "the new key must exist before the old one is revoked"
    assert client.deleted == ["DO801OLD"]


def test_key_rotate_can_keep_the_old_key_for_a_cutover(monkeypatch):
    client = FakeClient(keys=[{
        "name": "operationsdo-key", "access_key": "DO801OLD",
        "grants": [{"bucket": "operationsdo", "permission": "readwrite"}],
    }])
    monkeypatch.setattr(spaces, "client_from_ctx", lambda ctx: client)
    result = CliRunner().invoke(cli, [
        "spaces", "key-rotate", "--bucket", "operationsdo", "--keep-old", "--yes",
    ])
    assert result.exit_code == 0, result.output
    assert client.deleted == []
    assert "operationsdo do spaces key-delete DO801OLD" in result.output


# ── stdout discipline and object-key validation ─────────────────────────────


def test_json_output_is_parseable_when_a_temp_key_is_minted(monkeypatch):
    """Progress must not land on stdout.

    "minting a temporary full-access key" printed to stdout produced a status
    line followed by JSON: every --json consumer got a parse error that looked
    like the command had failed.
    """
    client = FakeClient()
    monkeypatch.setattr(spaces, "client_from_ctx", lambda ctx: client)
    monkeypatch.setattr(spaces, "_wait_until_usable", lambda *a, **k: None)
    monkeypatch.setattr(
        spaces, "s3_request",
        lambda *a, **k: FakeResponse(200, _objects_xml([("db-backups/a.gz", 100)])),
    )
    result = CliRunner().invoke(
        cli, ["do", "spaces", "size", "operationsdo", "--region", "fra1", "--json"]
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)          # must not raise
    assert payload["objects"] == 1
    assert "minting" in result.stderr


@pytest.mark.parametrize("key", ["", "   ", "db-backups/"])
def test_get_refuses_a_key_that_addresses_the_bucket(key):
    """S3 answers a bucket-shaped request with 200 and a listing.

    Downloading that and reporting success writes an XML document where a
    backup should be — which is only discovered when someone tries to restore.
    """
    result = CliRunner().invoke(cli, [
        "spaces", "get", "operationsdo", key, "--region", "fra1",
        "--access-key", "AK", "--secret-key", "SK",
    ])
    assert result.exit_code != 0
    assert "not an object key" in result.output


def test_get_refuses_an_xml_body_where_an_object_was_expected(monkeypatch, tmp_path):
    monkeypatch.setattr(
        spaces, "s3_request",
        lambda *a, **k: FakeResponse(
            200, LIST_BUCKETS_XML, headers={"Content-Type": "application/xml"}
        ),
    )
    result = CliRunner().invoke(cli, [
        "spaces", "get", "operationsdo", "some/key.gz", "--region", "fra1",
        "--out", str(tmp_path / "out.gz"),
        "--access-key", "AK", "--secret-key", "SK",
    ])
    assert result.exit_code != 0
    assert "did not return an object" in result.output
    assert not (tmp_path / "out.gz").exists()


def test_explicit_spaces_keys_need_no_digitalocean_token(monkeypatch):
    """A scoped bucket key should be enough on its own.

    Building the DigitalOcean client up front made every command demand a DO API
    token even when Spaces credentials were supplied directly — locking out the
    CI job or colleague who holds only a scoped key. It passed locally purely
    because a token happened to be discoverable there.
    """
    def explode(ctx):
        raise AssertionError("must not require a DigitalOcean token")

    monkeypatch.setattr(spaces, "client_from_ctx", explode)
    monkeypatch.setattr(
        spaces, "s3_request",
        lambda *a, **k: FakeResponse(200, _objects_xml([("db-backups/a.gz", 100)])),
    )
    result = CliRunner().invoke(cli, [
        "do", "spaces", "size", "operationsdo", "--region", "fra1", "--json",
        "--access-key", "AK", "--secret-key", "SK",
    ])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["bytes"] == 100


def test_spaces_client_create_writes_the_key_into_the_rc_without_printing_it(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from click.testing import CliRunner
    from operations.commands import spaces as SP
    import operations.ops_api as OA

    class Sp:
        def create_bucket(self, body, client=None):
            assert body == {"bucket": "b1", "region": "fra1", "replace_keys": False} and client == "app"
            return {"bucket": "b1", "access_key": "AK1", "secret_key": "SECRET-xyz"}

    monkeypatch.setattr(OA, "api_for", lambda *a, **k: SimpleNamespace(sdk=SimpleNamespace(do=SimpleNamespace(spaces=Sp()))))
    rc = tmp_path / "x.operationsdorc"
    rc.write_text("[DEFAULT]\nSPACES_BUCKET_CORE=old\n\n[production]\nA=1\n")
    res = CliRunner().invoke(SP.spaces_group, ["client", "app", "--create", "b1", "--rc", str(rc)], obj={"config": {}})
    assert res.exit_code == 0, res.output
    assert "SECRET-xyz" not in res.output
    text = rc.read_text()
    assert "SPACES_BUCKET_CORE=b1" in text and "SPACES_SECRET_KEY_CORE=SECRET-xyz" in text
    assert text.index("SPACES_SECRET_KEY_CORE") < text.index("[production]")


def test_spaces_client_create_conflict_is_a_clear_error(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from click.testing import CliRunner
    from operations.commands import spaces as SP
    import operations.ops_api as OA

    class Sp:
        def create_bucket(self, body, client=None):
            return {"conflict": "b1 already has a key (k); pass replace_keys"}

    monkeypatch.setattr(OA, "api_for", lambda *a, **k: SimpleNamespace(sdk=SimpleNamespace(do=SimpleNamespace(spaces=Sp()))))
    rc = tmp_path / "x.operationsdorc"
    rc.write_text("[DEFAULT]\n")
    res = CliRunner().invoke(SP.spaces_group, ["client", "app", "--create", "b1", "--rc", str(rc)], obj={"config": {}})
    assert res.exit_code != 0 and "--replace-key" in res.output


def test_spaces_client_create_checks_the_rc_before_minting_a_key(tmp_path, monkeypatch):
    """A key minted into an rc that cannot take it is lost (its secret is shown once): refuse first."""
    from types import SimpleNamespace
    from click.testing import CliRunner
    from operations.commands import spaces as SP
    import operations.ops_api as OA

    called = []

    class Sp:
        def create_bucket(self, body, client=None):
            called.append(body)
            return {"bucket": "b1", "access_key": "AK1", "secret_key": "SECRET-xyz"}

    monkeypatch.setattr(OA, "api_for", lambda *a, **k: SimpleNamespace(sdk=SimpleNamespace(do=SimpleNamespace(spaces=Sp()))))
    no_section = tmp_path / "empty.operationsdorc"
    no_section.write_text("")
    res = CliRunner().invoke(SP.spaces_group, ["client", "app", "--create", "b1", "--rc", str(no_section)], obj={"config": {}})
    assert res.exit_code != 0 and "Section [DEFAULT] not found" in res.output
    missing = tmp_path / "missing.operationsdorc"
    res = CliRunner().invoke(SP.spaces_group, ["client", "app", "--create", "b1", "--rc", str(missing)], obj={"config": {}})
    assert res.exit_code != 0 and "does not exist" in res.output
    assert called == []
