"""DigitalOcean Spaces — buckets and the keys that reach them.

Why this is not just ``operationsdo do databases``-style API calls
-----------------------------------------------
Spaces is two APIs wearing one name. The **keys** live in DigitalOcean's own v2
API (``/v2/spaces/keys``), authenticated with the same token as every other
``operationsdo`` command. The **buckets** do not exist there at all — they are S3, spoken
over ``https://<region>.digitaloceanspaces.com`` and signed with a Spaces access
key, which is a different credential entirely.

So ``operationsdo do spaces create`` does both halves, and the awkward part in the middle is
that you need a key to make a bucket and a bucket to scope a key to. It resolves
that by minting a full-access key, creating the bucket, minting the *scoped* key
you actually keep, and deleting the full-access one. The credential that could
reach every bucket on the account exists for about three seconds and is never
written down.

That per-bucket scoping is the fleet's existing convention — every Space on this
account has exactly one ``readwrite`` key granting access to itself and nothing
else — and it is what makes a leaked backup credential a contained problem.

Signing is done here rather than with boto3 on purpose: these are three
empty-bodied requests (PUT a bucket, GET the list, DELETE one), and adding a
30 MB AWS SDK to a CLI that gets pip-installed into every CI job to avoid forty
lines of HMAC is a bad trade.
"""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import os
import time
import xml.etree.ElementTree as ElementTree
from pathlib import Path
from urllib.parse import quote

import click
import requests

from operations.api_client import OpsApiClient
from operations.do_client import client_from_ctx

#: Where Spaces exists. Buckets are per-region and the name must be free in the
#: region you pick.
REGIONS = ("nyc3", "ams3", "sfo3", "sgp1", "fra1", "syd1", "blr1", "tor1")

#: sha256 of the empty string — every request here has an empty body.
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()

#: A new Spaces key is not always usable the instant the API returns it.
KEY_PROPAGATION_ATTEMPTS = 10
KEY_PROPAGATION_SLEEP = 3


def _say(message: str) -> None:
    """Progress and status, on stderr.

    Anything a machine might read — a table, a JSON document — belongs on
    stdout, and everything else has to stay off it. Printing "minting a
    temporary key" to stdout silently corrupted every `--json` result: the
    caller got a status line followed by JSON and a parse error, which looks
    like the command failed rather than like it talked over itself.
    """
    click.echo(message, err=True)


# ── SigV4, for the three S3 calls this needs ────────────────────────────────


def _sign(key: bytes, message: str) -> bytes:
    return hmac.new(key, message.encode("utf-8"), hashlib.sha256).digest()


def _signing_key(secret: str, date_stamp: str, region: str, service: str) -> bytes:
    """Derive the AWS4 signing key: date -> region -> service -> aws4_request."""
    dated = _sign(f"AWS4{secret}".encode("utf-8"), date_stamp)
    regioned = _sign(dated, region)
    serviced = _sign(regioned, service)
    return _sign(serviced, "aws4_request")


def _canonical_query(query: dict | None) -> str:
    """Sort and encode a query string the way SigV4 requires.

    The signature covers this string exactly, so the ordering and the encoding
    are part of the protocol rather than a style choice — an unsorted parameter
    is a 403 that looks like a bad secret.
    """
    if not query:
        return ""
    parts = []
    for key in sorted(query):
        value = query[key]
        if value is None:
            continue
        parts.append(f"{quote(str(key), safe='-_.~')}={quote(str(value), safe='-_.~')}")
    return "&".join(parts)


def s3_request(method: str, region: str, path: str, access_key: str, secret_key: str,
               timeout: int = 60, query: dict | None = None,
               stream: bool = False) -> requests.Response:
    """Send one signed, empty-bodied S3 request to a Spaces region endpoint.

    ``path`` is the canonical URI — ``/`` to list buckets, ``/<bucket>`` to
    create or delete one, ``/<bucket>/<key>`` to fetch an object. Path-style
    addressing is used throughout, because a virtual-host request for a bucket
    that does not exist yet has nowhere to resolve to.

    Every request this CLI makes has an empty body, which is why the payload
    hash is a constant. Uploading through here would need that to change.
    """
    host = f"{region}.digitaloceanspaces.com"
    now = datetime.datetime.now(datetime.timezone.utc)
    amz_date = now.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = now.strftime("%Y%m%d")
    canonical_qs = _canonical_query(query)

    canonical_headers = (
        f"host:{host}\n"
        f"x-amz-content-sha256:{EMPTY_SHA256}\n"
        f"x-amz-date:{amz_date}\n"
    )
    signed_headers = "host;x-amz-content-sha256;x-amz-date"
    canonical_request = "\n".join([
        method, path, canonical_qs, canonical_headers, signed_headers, EMPTY_SHA256,
    ])

    scope = f"{date_stamp}/{region}/s3/aws4_request"
    string_to_sign = "\n".join([
        "AWS4-HMAC-SHA256",
        amz_date,
        scope,
        hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
    ])
    signature = hmac.new(
        _signing_key(secret_key, date_stamp, region, "s3"),
        string_to_sign.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()

    headers = {
        "Host": host,
        "x-amz-content-sha256": EMPTY_SHA256,
        "x-amz-date": amz_date,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{scope}, "
            f"SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    url = f"https://{host}{path}"
    if canonical_qs:
        url = f"{url}?{canonical_qs}"
    return requests.request(
        method, url, headers=headers, timeout=timeout, stream=stream
    )


def _s3_error(resp: requests.Response) -> str:
    """Pull <Code>/<Message> out of an S3 error body, falling back to the status."""
    try:
        root = ElementTree.fromstring(resp.text)
        code = (root.findtext("Code") or "").strip()
        message = (root.findtext("Message") or "").strip()
        if code:
            return f"{code}: {message}" if message else code
    except ElementTree.ParseError:
        pass
    return f"HTTP {resp.status_code} {resp.text[:200]}"


# ── Spaces access keys (DigitalOcean v2 API) ────────────────────────────────


def list_keys(client) -> list[dict]:
    return client.paginate("/spaces/keys", "keys")


def create_key(client, name: str, grants: list[dict]) -> dict:
    """Create a Spaces key. The secret is in this response and nowhere else."""
    body = client.post("/spaces/keys", {"name": name, "grants": grants})
    key = body.get("key") or body.get("spaces_key") or body
    if not key.get("access_key") or not key.get("secret_key"):
        raise click.ClickException(
            f"DigitalOcean returned no usable key for {name!r}: {json.dumps(body)[:300]}"
        )
    return key


def delete_key(client, access_key: str) -> None:
    client.delete(f"/spaces/keys/{access_key}")


def _wait_until_usable(region: str, access_key: str, secret_key: str,
                       bucket: str | None = None) -> None:
    """Block until a freshly minted key is accepted, or give up loudly.

    A key is returned before it is necessarily live on the S3 endpoints, and the
    failure looks like bad credentials rather than a race — which sends you
    checking the secret you just copied correctly.

    The probe has to match what the key is allowed to do. A bucket-scoped key
    may not ListBuckets, so probing ``/`` with one returns 403 forever and the
    wait can only ever time out — which is exactly what it did the first time.
    Pass ``bucket`` for a scoped key and it probes that bucket instead.
    """
    path = f"/{bucket}" if bucket else "/"
    query = {"list-type": "2", "max-keys": "0"} if bucket else None
    for _ in range(KEY_PROPAGATION_ATTEMPTS):
        resp = s3_request("GET", region, path, access_key, secret_key, query=query)
        if resp.status_code == 200:
            return
        if resp.status_code not in (401, 403):
            raise click.ClickException(f"Spaces rejected the new key — {_s3_error(resp)}")
        time.sleep(KEY_PROPAGATION_SLEEP)
    raise click.ClickException(
        f"The new key was still not accepted after "
        f"{KEY_PROPAGATION_ATTEMPTS * KEY_PROPAGATION_SLEEP}s "
        f"(probing {path})."
    )


# ── credential resolution ───────────────────────────────────────────────────

#: rc / environment names the fleet already uses for Spaces credentials.
#:
#: Deliberately NOT including STORAGE_ACCESS_KEY / STORAGE_SECRET_KEY. Those name
#: an app's object storage, which in several of these repos is a MinIO container
#: with `admin`/`password` — handing those to DigitalOcean produces
#: "InvalidAccessKeyId", and the fix looks like a credential problem rather than
#: a wrong-credential problem. Only SPACES_* unambiguously means Spaces.
ACCESS_KEYS = ("SPACES_ACCESS_KEY", "SPACES_API_KEY", "SPACES_KEY")
SECRET_KEYS = ("SPACES_SECRET_KEY", "SPACES_API_SECRET", "SPACES_SECRET")


def _from_config(config: dict, names) -> str:
    import os

    for name in names:
        value = (config.get(name) or "").strip()
        if value:
            return value
    for name in names:
        value = (os.environ.get(name) or "").strip()
        if value:
            return value
    return ""


class EphemeralAdminKey:
    """A full-access Spaces key that exists only for the length of a `with`.

    Creating a bucket needs a credential that is not scoped to a bucket, which
    is precisely the credential you do not want lying around afterwards.
    """

    def __init__(self, client, region: str, keep: bool = False):
        self.client = client
        self.region = region
        self.keep = keep
        self.key = None

    def __enter__(self):
        name = f"ops-cli-temp-{int(time.time())}"
        _say(f"→ minting a temporary full-access key ({name})")
        self.key = create_key(
            self.client, name, [{"bucket": "", "permission": "fullaccess"}]
        )
        _wait_until_usable(self.region, self.key["access_key"], self.key["secret_key"])
        return self.key["access_key"], self.key["secret_key"]

    def __exit__(self, *exc):
        if not self.key or self.keep:
            return False
        try:
            delete_key(self.client, self.key["access_key"])
            _say("→ temporary full-access key deleted")
        except Exception as error:  # noqa: BLE001
            # Say so loudly: a forgotten full-access key is exactly the sort of
            # credential that outlives the reason it was made.
            click.echo(click.style(
                f"!  Could not delete the temporary key {self.key['access_key']}: {error}\n"
                f"   Remove it by hand: operationsdo do spaces key-delete {self.key['access_key']}",
                fg="red",
            ), err=True)
        return False


def _resolve_s3_credentials(ctx, region, access_key, secret_key):
    """Explicit flags, then the rc/env, then nothing (caller mints a temp key)."""
    config = ctx.obj.get("config") or {}
    access = access_key or _from_config(config, ACCESS_KEYS)
    secret = secret_key or _from_config(config, SECRET_KEYS)
    return (access, secret) if access and secret else (None, None)


# ── commands ────────────────────────────────────────────────────────────────


@click.group("spaces")
@click.pass_context
def spaces_group(ctx):
    """Create and inspect DigitalOcean Spaces buckets and their access keys."""


@spaces_group.command("list")
@click.option("--region", default="fra1", show_default=True, type=click.Choice(REGIONS))
@click.option("--access-key", default=None, help="Spaces access key (else from the rc, else temporary).")
@click.option("--secret-key", default=None, help="Spaces secret key.")
@click.option("--json", "as_json", is_flag=True, help="Emit the bucket list as JSON.")
@click.pass_context
def list_spaces(ctx, region, access_key, secret_key, as_json):
    """List buckets in a region.

    There is no DigitalOcean API for this — it is an S3 ListBuckets, so it needs
    a Spaces key. With none configured, a temporary full-access key is minted
    and deleted around the call.
    """
    access, secret = _resolve_s3_credentials(ctx, region, access_key, secret_key)

    def _list(a, s):
        resp = s3_request("GET", region, "/", a, s)
        if resp.status_code != 200:
            raise click.ClickException(f"Could not list buckets — {_s3_error(resp)}")
        root = ElementTree.fromstring(resp.text)
        ns = {"s3": root.tag.split("}")[0].strip("{")} if "}" in root.tag else {}
        finder = "s3:Buckets/s3:Bucket" if ns else "Buckets/Bucket"
        return [
            {
                "name": b.findtext("s3:Name" if ns else "Name", namespaces=ns or None),
                "created_at": b.findtext(
                    "s3:CreationDate" if ns else "CreationDate", namespaces=ns or None
                ),
            }
            for b in root.findall(finder, ns or None)
        ]

    if access:
        buckets = _list(access, secret)
    else:
        with EphemeralAdminKey(client_from_ctx(ctx), region) as (a, s):
            buckets = _list(a, s)

    if as_json:
        click.echo(json.dumps(buckets, indent=2))
        return
    if not buckets:
        click.echo(f"No Spaces buckets in {region}.")
        return
    click.echo(f"{'NAME':40s}  CREATED")
    for bucket in buckets:
        click.echo(f"{bucket['name']:40s}  {bucket['created_at']}")


@spaces_group.command("create")
@click.argument("name")
@click.option("--region", default="fra1", show_default=True, type=click.Choice(REGIONS),
              help="Region for the bucket. Prefer one that is NOT where the thing "
                   "you are backing up runs.")
@click.option("--key-name", default=None, help="Name for the scoped key (default: <bucket>-key).")
@click.option("--no-key", is_flag=True, help="Create the bucket only; do not mint a scoped key.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--json", "as_json", is_flag=True, help="Emit the result as JSON.")
@click.pass_context
def create_space(ctx, name, region, key_name, no_key, yes, as_json):
    """Create a Spaces bucket and a key scoped to it, and nothing else.

    \b
      operationsdo do spaces create myapp-assets --region fra1

    Prints the scoped key and secret ONCE — DigitalOcean will not show the
    secret again. A Space bills at a flat monthly rate whether or not you put
    anything in it.
    """
    if not yes:
        click.echo(f"Create Spaces bucket {name!r} in {region}, "
                   f"{'without' if no_key else 'with'} a scoped access key.")
        click.echo("A Space carries a flat monthly charge on this account.")
        click.confirm("Proceed?", abort=True)

    client = client_from_ctx(ctx)
    access, secret = _resolve_s3_credentials(ctx, region, None, None)
    created = False

    def _create(a, s):
        resp = s3_request("PUT", region, f"/{name}", a, s)
        if resp.status_code in (200, 201, 204):
            return True
        if resp.status_code == 409 or "BucketAlreadyOwnedByYou" in resp.text:
            _say(f"   bucket {name!r} already exists in {region}; leaving it alone.")
            return False
        raise click.ClickException(f"Could not create {name!r} — {_s3_error(resp)}")

    _say(f"→ creating bucket {name!r} in {region}")
    if access:
        created = _create(access, secret)
    else:
        with EphemeralAdminKey(client, region) as (a, s):
            created = _create(a, s)

    result = {
        "bucket": name,
        "region": region,
        "created": created,
        "endpoint": f"https://{region}.digitaloceanspaces.com",
        "url": f"https://{name}.{region}.digitaloceanspaces.com",
    }

    if not no_key:
        scoped_name = key_name or f"{name}-key"
        _say(f"→ minting a key scoped to {name!r} only ({scoped_name})")
        key = create_key(
            client, scoped_name, [{"bucket": name, "permission": "readwrite"}]
        )
        result["key_name"] = scoped_name
        result["access_key"] = key["access_key"]
        result["secret_key"] = key["secret_key"]
        _wait_until_usable(region, key["access_key"], key["secret_key"], bucket=name)

    if as_json:
        click.echo(json.dumps(result, indent=2))
        return

    click.echo(click.style("✓ ", fg="green") + f"{name} ready in {region}")
    click.echo(f"   endpoint  {result['endpoint']}")
    click.echo(f"   bucket    {name}")
    if not no_key:
        click.echo(f"   key       {result['access_key']}")
        click.echo(f"   secret    {result['secret_key']}")
        click.echo(click.style(
            "   The secret is shown once — DigitalOcean will not display it again.",
            fg="yellow",
        ))


@spaces_group.command("keys")
@click.option("--json", "as_json", is_flag=True, help="Emit the raw API objects.")
@click.pass_context
def list_spaces_keys(ctx, as_json):
    """List Spaces access keys and what each one may reach."""
    client = client_from_ctx(ctx)
    keys = list_keys(client)
    if as_json:
        click.echo(json.dumps(keys, indent=2))
        return
    if not keys:
        click.echo("No Spaces access keys on this account.")
        return
    click.echo(f"{'NAME':28s}  {'ACCESS KEY':22s}  GRANTS")
    for key in keys:
        grants = ", ".join(
            f"{g.get('bucket') or '*ALL*'}:{g.get('permission')}"
            for g in (key.get("grants") or [])
        ) or "(none)"
        click.echo(f"{(key.get('name') or '?')[:28]:28s}  "
                   f"{(key.get('access_key') or '?')[:22]:22s}  {grants}")


@spaces_group.command("key-create")
@click.option("--name", required=True, help="Name for the key.")
@click.option("--bucket", required=True,
              help="Bucket to scope it to. Pass '*' for full access to every bucket.")
@click.option("--permission", default="readwrite",
              type=click.Choice(["read", "readwrite", "fullaccess"]), show_default=True)
@click.pass_context
def create_spaces_key(ctx, name, bucket, permission):
    """Mint a Spaces key scoped to one bucket. The secret is printed once."""
    client = client_from_ctx(ctx)
    grant_bucket = "" if bucket == "*" else bucket
    if not grant_bucket and permission != "fullaccess":
        permission = "fullaccess"
    key = create_key(client, name, [{"bucket": grant_bucket, "permission": permission}])
    click.echo(f"access key  {key['access_key']}")
    click.echo(f"secret key  {key['secret_key']}")
    click.echo(click.style("The secret is shown once.", fg="yellow"))


@spaces_group.command("key-delete")
@click.argument("access_key")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.pass_context
def delete_spaces_key(ctx, access_key, yes):
    """Revoke a Spaces access key.

    Anything still using it stops being able to read or write immediately.
    """
    client = client_from_ctx(ctx)
    match = next(
        (k for k in list_keys(client) if k.get("access_key") == access_key), None
    )
    if match:
        grants = ", ".join(
            f"{g.get('bucket') or '*ALL*'}:{g.get('permission')}"
            for g in (match.get("grants") or [])
        )
        click.echo(f"{match.get('name')} — {grants}")
    if not yes:
        click.confirm(f"Revoke {access_key}?", abort=True)
    delete_key(client, access_key)
    click.echo(f"Revoked {access_key}.")


# ── objects: listing, sizing, fetching ──────────────────────────────────────


def _xml_children(root, tag):
    """Find children by tag, tolerating the S3 namespace being present or not."""
    namespace = root.tag.split("}")[0].strip("{") if "}" in root.tag else ""
    if namespace:
        return root.findall(f"{{{namespace}}}{tag}")
    return root.findall(tag)


def _xml_text(node, tag):
    namespace = node.tag.split("}")[0].strip("{") if "}" in node.tag else ""
    return node.findtext(f"{{{namespace}}}{tag}" if namespace else tag)


def list_objects(region, bucket, access_key, secret_key, prefix="", limit=None):
    """Page through ListObjectsV2. Returns [{key, size, last_modified}].

    S3 caps a page at 1000 keys and signals more with a continuation token —
    a listing that ignores it silently under-reports a bucket, which for a
    "how much am I storing" question is the whole answer.
    """
    objects, token = [], None
    while True:
        query = {"list-type": "2", "max-keys": "1000"}
        if prefix:
            query["prefix"] = prefix
        if token:
            query["continuation-token"] = token
        resp = s3_request("GET", region, f"/{bucket}", access_key, secret_key, query=query)
        if resp.status_code != 200:
            raise click.ClickException(f"Could not list {bucket!r} — {_s3_error(resp)}")
        root = ElementTree.fromstring(resp.text)
        for node in _xml_children(root, "Contents"):
            objects.append({
                "key": _xml_text(node, "Key"),
                "size": int(_xml_text(node, "Size") or 0),
                "last_modified": _xml_text(node, "LastModified"),
            })
            if limit and len(objects) >= limit:
                return objects
        if (_xml_text(root, "IsTruncated") or "false").lower() != "true":
            return objects
        token = _xml_text(root, "NextContinuationToken")
        if not token:
            return objects


def _human(num):
    value = float(num or 0)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _with_credentials(ctx, region, access_key, secret_key, bucket=None):
    """Yield usable S3 credentials, minting a temporary key only if needed.

    The DigitalOcean client is built **only** when a temporary key is actually
    required. Constructing it up front made every one of these commands demand a
    DO API token even when the caller had supplied Spaces keys directly — which
    locks out exactly the people who should be able to use them: a CI job or a
    colleague holding a scoped bucket key and nothing else.
    """
    access, secret = _resolve_s3_credentials(ctx, region, access_key, secret_key)
    if access:
        return access, secret, None
    return None, None, EphemeralAdminKey(client_from_ctx(ctx), region)


@spaces_group.command("ls")
@click.argument("bucket")
@click.option("--region", default="fra1", show_default=True, type=click.Choice(REGIONS))
@click.option("--prefix", default="", help="Only keys under this prefix.")
@click.option("--limit", type=int, default=50, show_default=True, help="Rows to print (0 = all).")
@click.option("--access-key", default=None)
@click.option("--secret-key", default=None)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def list_bucket_objects(ctx, bucket, region, prefix, limit, access_key, secret_key, as_json):
    """List objects in a bucket."""
    access, secret, temp = _with_credentials(ctx, region, access_key, secret_key, bucket)
    if temp:
        with temp as (access, secret):
            objects = list_objects(region, bucket, access, secret, prefix)
    else:
        objects = list_objects(region, bucket, access, secret, prefix)

    if as_json:
        click.echo(json.dumps(objects, indent=2))
        return
    if not objects:
        click.echo(f"No objects in {bucket}" + (f" under {prefix!r}." if prefix else "."))
        return
    shown = objects if not limit else objects[:limit]
    click.echo(f"{'SIZE':>10s}  {'MODIFIED':20s}  KEY")
    for obj in shown:
        click.echo(f"{_human(obj['size']):>10s}  {(obj['last_modified'] or '')[:19]:20s}  {obj['key']}")
    if limit and len(objects) > limit:
        click.echo(f"... {len(objects) - limit} more (use --limit 0)")


@spaces_group.command("size")
@click.argument("bucket")
@click.option("--region", default="fra1", show_default=True, type=click.Choice(REGIONS))
@click.option("--prefix", default="", help="Only measure under this prefix.")
@click.option("--depth", type=int, default=1, show_default=True,
              help="How many path segments to group the breakdown by.")
@click.option("--access-key", default=None)
@click.option("--secret-key", default=None)
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def bucket_size(ctx, bucket, region, prefix, depth, access_key, secret_key, as_json):
    """How much a bucket holds, and where it went.

    Spaces bills on stored bytes past the included allowance, and the useful
    form of that number is not one total but which prefix is responsible — a
    backup job whose retention quietly stopped working shows up here as one
    folder that keeps growing.
    """
    access, secret, temp = _with_credentials(ctx, region, access_key, secret_key, bucket)
    if temp:
        with temp as (access, secret):
            objects = list_objects(region, bucket, access, secret, prefix)
    else:
        objects = list_objects(region, bucket, access, secret, prefix)

    total = sum(o["size"] for o in objects)
    groups: dict[str, dict] = {}
    for obj in objects:
        segments = obj["key"].split("/")
        label = "/".join(segments[:depth]) if len(segments) > depth else obj["key"]
        entry = groups.setdefault(label, {"objects": 0, "bytes": 0})
        entry["objects"] += 1
        entry["bytes"] += obj["size"]

    if as_json:
        click.echo(json.dumps({
            "bucket": bucket, "region": region, "prefix": prefix,
            "objects": len(objects), "bytes": total,
            "breakdown": [{"prefix": k, **v} for k, v in sorted(
                groups.items(), key=lambda kv: -kv[1]["bytes"])],
        }, indent=2))
        return

    click.echo(f"{bucket} ({region}){' /' + prefix if prefix else ''}")
    click.echo(f"  {len(objects)} objects, {_human(total)}")
    if groups:
        click.echo()
        click.echo(f"  {'BYTES':>10s}  {'OBJECTS':>8s}  PREFIX")
        for label, entry in sorted(groups.items(), key=lambda kv: -kv[1]["bytes"])[:20]:
            click.echo(f"  {_human(entry['bytes']):>10s}  {entry['objects']:>8d}  {label}")


@spaces_group.command("get")
@click.argument("bucket")
@click.argument("key")
@click.option("--region", default="fra1", show_default=True, type=click.Choice(REGIONS))
@click.option("--out", "out_path", default=None,
              help="Where to write it (default: the key's basename in the current directory).")
@click.option("--access-key", default=None)
@click.option("--secret-key", default=None)
@click.pass_context
def get_object(ctx, bucket, key, region, out_path, access_key, secret_key):
    """Download one object.

    \b
      operationsdo do spaces get myapp-assets backups/.../2026-09-05.sql.gz
      operationsdo do spaces get myapp-assets <key> --out /tmp/restore.sql.gz

    Streams to disk rather than into memory, because the things worth pulling
    out of a backup bucket are the large ones. It writes to a .part file and
    renames on success, so an interrupted download never leaves something that
    looks like a complete dump.
    """
    # An empty key, or one ending in "/", addresses the BUCKET rather than an
    # object — and S3 answers that with a 200 and a bucket listing. Without this
    # check the listing gets written to disk and reported as a successful
    # download, which is how you end up "restoring" a 1.5 KB XML document.
    key = (key or "").strip()
    if not key or key.endswith("/"):
        raise click.ClickException(
            f"{key!r} is not an object key. Pass the full key — `operationsdo do spaces ls "
            f"{bucket}` will show them."
        )

    access, secret, temp = _with_credentials(ctx, region, access_key, secret_key, bucket)

    target = Path(out_path or key.rsplit("/", 1)[-1]).expanduser()
    if target.exists():
        click.confirm(f"{target} exists. Overwrite?", abort=True)
    staging = target.with_suffix(target.suffix + ".part")

    def _download(a, s):
        path = "/" + bucket + "/" + "/".join(quote(p, safe="") for p in key.split("/"))
        resp = s3_request("GET", region, path, a, s, timeout=600, stream=True)
        if resp.status_code != 200:
            raise click.ClickException(f"Could not fetch {key!r} — {_s3_error(resp)}")
        # A 200 carrying XML means S3 answered a different question — a bucket
        # listing, or an error body some gateways return with a 200.
        content_type = (resp.headers.get("Content-Type") or "").lower()
        if content_type.startswith("application/xml") or content_type.startswith("text/xml"):
            raise click.ClickException(
                f"{key!r} did not return an object (the response is XML). "
                "Check the key with `operationsdo do spaces ls`."
            )
        expected = int(resp.headers.get("Content-Length") or 0)
        written = 0
        target.parent.mkdir(parents=True, exist_ok=True)
        with staging.open("wb") as handle:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                handle.write(chunk)
                written += len(chunk)
                if expected:
                    click.echo(
                        f"\r   {_human(written)} / {_human(expected)}", nl=False, err=True
                    )
        if expected:
            click.echo("\r" + " " * 40 + "\r", nl=False, err=True)
        if expected and written != expected:
            staging.unlink(missing_ok=True)
            raise click.ClickException(
                f"Truncated download: got {written} of {expected} bytes."
            )
        staging.replace(target)
        return written

    if temp:
        with temp as (a, s):
            written = _download(a, s)
    else:
        written = _download(access, secret)

    click.echo(click.style("✓ ", fg="green") + f"{target} ({_human(written)})")


@spaces_group.command("key-rotate")
@click.option("--bucket", required=True, help="Bucket whose key should be replaced.")
@click.option("--name", default=None, help="Name for the new key (default: <bucket>-key).")
@click.option("--permission", default="readwrite",
              type=click.Choice(["read", "readwrite"]), show_default=True)
@click.option("--keep-old", is_flag=True,
              help="Mint the new key but do NOT revoke the old one yet.")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
@click.option("--json", "as_json", is_flag=True)
@click.pass_context
def rotate_spaces_key(ctx, bucket, name, permission, keep_old, yes, as_json):
    """Replace the access key for one bucket.

    The new key is created FIRST and printed, then the old ones are revoked —
    so there is a moment where both work and none where neither does. Even so,
    anything still holding the old credential stops working the instant it is
    revoked, so update the consumers before you run this without --keep-old.

    \b
      operationsdo do spaces key-rotate --bucket myapp-assets --keep-old   # get the new one
      # ... update the rc / CI variables / the app's storage endpoint ...
      operationsdo do spaces key-rotate --bucket myapp-assets              # and cut the old one
    """
    client = client_from_ctx(ctx)
    existing = [
        k for k in list_keys(client)
        if any((g.get("bucket") or "") == bucket for g in (k.get("grants") or []))
    ]

    if existing:
        click.echo(f"Existing keys granting {bucket!r}:")
        for key in existing:
            click.echo(f"  {key.get('name')}  {key.get('access_key')}")
    else:
        click.echo(f"No existing key grants {bucket!r}; this will just create one.")

    if not yes:
        action = ("Create a new key and LEAVE the old ones in place"
                  if keep_old else
                  f"Create a new key and REVOKE the {len(existing)} above")
        click.confirm(f"{action}. Proceed?", abort=True)

    new_name = name or f"{bucket}-key-{int(time.time())}"
    new_key = create_key(
        client, new_name, [{"bucket": bucket, "permission": permission}]
    )
    click.echo(f"→ new key {new_name}")
    click.echo(f"   access key  {new_key['access_key']}")
    click.echo(f"   secret key  {new_key['secret_key']}")
    click.echo(click.style("   The secret is shown once.", fg="yellow"))

    revoked = []
    if not keep_old:
        for key in existing:
            if key.get("access_key") == new_key["access_key"]:
                continue
            try:
                delete_key(client, key["access_key"])
                revoked.append(key["access_key"])
                click.echo(f"→ revoked {key.get('name')} ({key['access_key']})")
            except Exception as error:  # noqa: BLE001
                click.echo(click.style(
                    f"!  Could not revoke {key['access_key']}: {error}", fg="red"
                ), err=True)
    else:
        click.echo("   Old keys left in place — revoke them once consumers are updated:")
        for key in existing:
            click.echo(f"     operationsdo do spaces key-delete {key['access_key']}")

    if as_json:
        click.echo(json.dumps({
            "bucket": bucket, "name": new_name,
            "access_key": new_key["access_key"], "secret_key": new_key["secret_key"],
            "revoked": revoked,
        }, indent=2))


# ── copy, server side, through operations.do ────────────────────────────────


def _bucket_and_prefix(spec: str) -> tuple[str, str]:
    """``bucket/some/prefix`` → (``bucket``, ``some/prefix/``); ``bucket`` → (``bucket``, ``""``)."""
    bucket, _, prefix = spec.strip().strip("/").partition("/")
    prefix = prefix.strip("/")
    return bucket, f"{prefix}/" if prefix else ""


def _copy_api(ctx, api_url: str | None):
    """The operations.do client for `copy`: OPERATIONS_API_URL / OPERATIONS_API_KEY from the
    environment first (so a one-off run against a local operations.do needs no rc edit), then the
    rc; --api-url beats both."""
    config = ctx.obj.get("config") or {}
    key = (os.environ.get("OPERATIONS_API_KEY") or config.get("OPERATIONS_API_KEY") or "").strip()
    url = (api_url or os.environ.get("OPERATIONS_API_URL") or config.get("OPERATIONS_API_URL")
           or "").strip()
    if not key or not url:
        raise click.UsageError(
            "copy runs on operations.do: set OPERATIONS_API_KEY and OPERATIONS_API_URL (rc or "
            "environment), or pass --api-url.")
    if "localhost" in url or "127.0.0.1" in url:
        _say(f"target: {url}  ← LOCAL operations.do")
    return OpsApiClient(url, key)


def _relative_keys(lines: list[str], source_prefix: str) -> list[str] | None:
    """The --key/--keys-from entries as keys relative to the source prefix, or None when none were
    given. A full key or a public URL is cut to what follows the source prefix."""
    out = []
    for line in lines:
        entry = line.strip()
        if not entry or entry.startswith("#"):
            continue
        if source_prefix and source_prefix in entry:
            entry = entry.split(source_prefix, 1)[1]
        out.append(entry.lstrip("/"))
    return sorted(set(out)) if (out or lines) else None


@spaces_group.command("copy")
@click.argument("source")
@click.argument("destination")
@click.option("--region", default="fra1", show_default=True, type=click.Choice(REGIONS),
              help="Region of BOTH buckets (a cross-region copy is refused).")
@click.option("--acl", default="private", show_default=True,
              type=click.Choice(["private", "public-read"]), help="ACL of the copied objects.")
@click.option("--skip-existing/--overwrite", "skip_existing", default=True, show_default=True,
              help="Leave an object that already exists at the destination alone, or replace it.")
@click.option("--dry-run", is_flag=True, help="List what would be copied; copy nothing.")
@click.option("--key", "keys", multiple=True,
              help="Copy only this object (relative to the source prefix). Repeatable.")
@click.option("--keys-from", type=click.File("r"), default=None,
              help="File of objects to copy, one per line: relative keys, full keys or public URLs "
                   "(cut down to the part after the source prefix). '-' reads stdin.")
@click.option("--api-url", default=None, help="Override OPERATIONS_API_URL (e.g. http://localhost:7010).")
@click.option("--json", "as_json", is_flag=True, help="Emit operations.do's answer as JSON.")
@click.pass_context
def copy_objects(ctx, source, destination, region, acl, skip_existing, dry_run, keys, keys_from,
                 api_url, as_json):
    """Copy every object under SOURCE to DESTINATION, server side.

    SOURCE and DESTINATION are BUCKET or BUCKET/PREFIX. Each object keeps its key relative to the
    source prefix:

      operationsdo do spaces copy media/videos/ archive/2026/videos/ --acl public-read

    copies media/videos/en/a.webm to archive/2026/videos/en/a.webm. operations.do does the work
    with S3 CopyObject inside the region, so no bytes pass through this machine, and it holds the
    DigitalOcean credential — this needs only OPERATIONS_API_KEY: account-level, or scoped to the
    clients that own both buckets (read on the source's, write on the destination's). Nothing is
    deleted from the source. --key / --keys-from narrow the copy to the listed objects (e.g. the
    current render of each video, not the superseded ones beside it).
    """
    src_bucket, src_prefix = _bucket_and_prefix(source)
    dst_bucket, dst_prefix = _bucket_and_prefix(destination)
    wanted = _relative_keys(list(keys) + (keys_from.read().splitlines() if keys_from else []),
                            src_prefix)
    api = _copy_api(ctx, api_url)
    verb = "planning" if dry_run else "copying"
    _say(f"→ {verb} {src_bucket}/{src_prefix} → {dst_bucket}/{dst_prefix} ({region}, {acl}, "
         f"{'skip existing' if skip_existing else 'overwrite'}) on operations.do …")
    args = dict(source_prefix=src_prefix, destination_prefix=dst_prefix, region=region, acl=acl,
                overwrite=not skip_existing, dry_run=dry_run)
    if wanted is not None:
        args["keys"] = wanted
        _say(f"   only {len(wanted)} listed object(s)")
    spaces_api = api.sdk.do.spaces
    if hasattr(spaces_api, "copy"):
        data = spaces_api.copy(src_bucket, dst_bucket, **args)
    else:  # an SDK older than 0.7.0: the same request through its transport
        data = api.post("/do/spaces/copy", {"source_bucket": src_bucket,
                                            "destination_bucket": dst_bucket, **args})

    if as_json:
        click.echo(json.dumps(data, indent=2))
    else:
        rows = ([("would copy" if dry_run else "copied", r) for r in data.get("copied") or []]
                + [("skipped", r) for r in data.get("skipped") or []]
                + [("FAILED", r) for r in data.get("failed") or []])
        if rows:
            click.echo(f"{'RESULT':10s}  {'SIZE':>10s}  KEY")
            for result, row in rows:
                line = f"{result:10s}  {_human(row.get('size') or 0):>10s}  {row.get('key')}"
                if row.get("error"):
                    line += f"  ({row['error']})"
                click.echo(line)
        else:
            click.echo(f"No objects under {src_bucket}/{src_prefix}.")
    for key in data.get("missing") or []:
        _say(click.style(f"!  not under the source prefix: {key}", fg="yellow"))
    _say(f"{'would copy' if dry_run else 'copied'} {len(data.get('copied') or [])}, "
         f"skipped {len(data.get('skipped') or [])}, failed {len(data.get('failed') or [])} "
         f"({_human(data.get('bytes') or 0)})")
    if data.get("failed"):
        ctx.exit(1)


# ── a bucket behind the CDN on a custom domain, through operations.do ─────────────────────────

CDN_TTLS = ("60", "600", "3600", "86400", "604800")
#: Between two ensure calls while the certificate is still being issued.
CDN_RETRY_SLEEP = 10.0


@spaces_group.group("cdn")
def cdn_group():
    """CDN endpoints in front of Spaces buckets, on your own domain (via operations.do)."""


@cdn_group.command("list")
@click.option("--api-url", default=None, help="Override OPERATIONS_API_URL (e.g. http://localhost:7010).")
@click.option("--json", "as_json", is_flag=True, help="Emit operations.do's answer as JSON.")
@click.pass_context
def cdn_list(ctx, api_url, as_json):
    """The account's CDN endpoints: origin, CDN host, custom domain, ttl, certificate state.

    A client-scoped OPERATIONS_API_KEY sees only its own buckets' endpoints.
    """
    api = _copy_api(ctx, api_url)
    spaces_api = api.sdk.do.spaces
    data = (spaces_api.cdn_endpoints() if hasattr(spaces_api, "cdn_endpoints")
            else api.get("/do/spaces/cdn"))
    rows = data.get("endpoints") or []
    if as_json:
        click.echo(json.dumps(data, indent=2))
        return
    if not rows:
        click.echo("No CDN endpoints.")
        return
    click.echo(f"{'ORIGIN':48s}  {'CUSTOM DOMAIN':28s}  {'TTL':>6s}  CERTIFICATE")
    for row in rows:
        cert = (f"{row.get('certificate_state') or '?'} ({row['certificate_id']})"
                if row.get("certificate_id") else "-")
        click.echo(f"{row.get('origin') or '':48s}  {row.get('custom_domain') or '-':28s}  "
                   f"{row.get('ttl') or '':>6}  {cert}")


def _cdn_line(label: str, row: dict | None, describe: str) -> None:
    if row:
        click.echo(f"{label:12s} {row.get('action') or '':14s} {describe}")


@cdn_group.command("ensure")
@click.argument("bucket")
@click.option("--domain", required=True, help="Your hostname for the CDN, e.g. media.example.com.")
@click.option("--region", default="fra1", show_default=True, type=click.Choice(REGIONS))
@click.option("--ttl", default="3600", show_default=True, type=click.Choice(CDN_TTLS),
              help="CDN cache TTL in seconds.")
@click.option("--wait", "wait_seconds", default=300, show_default=True, type=int,
              help="Seconds to keep re-running while the certificate is being issued (0 = once).")
@click.option("--dry-run", is_flag=True, help="Report what would be created or changed; change nothing.")
@click.option("--api-url", default=None, help="Override OPERATIONS_API_URL (e.g. http://localhost:7010).")
@click.option("--json", "as_json", is_flag=True, help="Emit operations.do's answer as JSON.")
@click.pass_context
def cdn_ensure(ctx, bucket, domain, region, ttl, wait_seconds, dry_run, api_url, as_json):
    """Serve BUCKET through DigitalOcean's CDN at https://DOMAIN — idempotent.

    operations.do (which holds the DigitalOcean token) creates or reuses, in order:

    \b
      1. a Let's Encrypt certificate for DOMAIN (its zone must be DNS-hosted by DigitalOcean),
      2. the CDN endpoint for <bucket>.<region>.digitaloceanspaces.com with DOMAIN + certificate,
      3. CNAME DOMAIN -> <bucket>.<region>.cdn.digitaloceanspaces.com.

    \b
      operationsdo do spaces cdn ensure myapp-assets --domain media.example.com

    Nothing else is touched: another record at DOMAIN, or DOMAIN on another bucket's endpoint, is
    refused. A new certificate takes a minute or two; the command re-runs until it is issued (up
    to --wait seconds). A client-scoped key needs client:<slug>:write and
    client:<slug>:dns:<zone-or-name>:write.
    """
    api = _copy_api(ctx, api_url)
    spaces_api = api.sdk.do.spaces
    domain = domain.strip().lower().rstrip(".")
    args = dict(region=region, ttl=int(ttl), dry_run=dry_run)

    def call():
        if hasattr(spaces_api, "ensure_cdn"):
            return spaces_api.ensure_cdn(bucket, domain, **args)
        return api.post("/do/spaces/cdn", {"bucket": bucket, "domain": domain, **args})

    _say(f"→ {'planning' if dry_run else 'ensuring'} {bucket} ({region}) at https://{domain} "
         "on operations.do …")
    deadline = time.monotonic() + max(0, wait_seconds)
    data = call()
    while data.get("status") == "pending_certificate" and time.monotonic() < deadline:
        _say(f"   certificate {(data.get('certificate') or {}).get('id')} still pending — "
             f"retrying in {int(CDN_RETRY_SLEEP)}s")
        time.sleep(CDN_RETRY_SLEEP)
        data = call()

    if as_json:
        click.echo(json.dumps(data, indent=2))
    else:
        cert, endpoint, record = (data.get("certificate"), data.get("endpoint"),
                                  data.get("dns_record"))
        _cdn_line("certificate", cert, f"{(cert or {}).get('id') or '(new)'} "
                                       f"{(cert or {}).get('state') or ''}".rstrip())
        _cdn_line("endpoint", endpoint, f"{(endpoint or {}).get('origin')} → "
                                        f"{(endpoint or {}).get('custom_domain')}")
        _cdn_line("dns", record, f"{(record or {}).get('type')} {(record or {}).get('fqdn')} → "
                                 f"{(record or {}).get('data')}")
        click.echo(f"cdn url      {data.get('cdn_url')}  ({data.get('status')})")
    if data.get("status") == "pending_certificate":
        _say(click.style(f"!  {data.get('problem')}", fg="yellow"))
        ctx.exit(1)


@spaces_group.command("client")
@click.argument("client")
@click.option("--create", "bucket", default=None,
              help="Create this bucket for CLIENT (find-or-create) with a key scoped to it.")
@click.option("--region", default="fra1", show_default=True, type=click.Choice(REGIONS))
@click.option("--rc", "rc_path", type=click.Path(dir_okay=False, path_type=Path), default=None,
              help="With --create: write bucket, region, endpoint and the NEW key into this rc "
                   "(the secret is never printed).")
@click.option("--section", default="DEFAULT", show_default=True, help="rc section to write into.")
@click.option("--suffix", default="_CORE", show_default=True,
              help="Key-name suffix: SPACES_BUCKET<suffix>, SPACES_ACCESS_KEY<suffix>, …")
@click.option("--replace-key", is_flag=True, help="With --create: the bucket already has a key — mint a new one "
              "and revoke the old (whoever holds the old key loses access).")
@click.option("--token", default=None, help="operations.do key (default: the rc's, else the admin token).")
@click.pass_context
def client_spaces(ctx, client, bucket, region, rc_path, section, suffix, replace_key, token):
    """CLIENT's buckets and scoped keys THROUGH operations.do (no DigitalOcean token here).

    With --create: find-or-create the bucket and mint one key scoped to it. The secret exists only in
    operations.do's answer; with --rc it goes straight into the rc, otherwise it is not shown at all.
    """
    from operations.ops_api import api_for
    api = api_for(ctx.obj.get("config") or {}, token=token)
    spaces = api.sdk.do.spaces
    if not bucket:
        data = spaces.buckets(client=client) or {}
        click.echo(f"{data.get('client', client)}: buckets {', '.join(data.get('buckets') or []) or '(none)'}")
        for k in data.get("keys") or []:
            grants = ", ".join(f"{g.get('bucket')}:{g.get('permission')}" for g in k.get("grants") or [])
            click.echo(f"  key {k.get('access_key') or k.get('name')}  {k.get('name') or ''}  {grants}")
        return
    if rc_path is None:
        raise click.ClickException("--create needs --rc: the new secret is shown once and goes into the rc")
    # Check the rc can take the key BEFORE asking for one: the secret exists only in this one answer, so a
    # write that fails afterwards (no file, no [section]) loses it and the next run needs --replace-key.
    from operations.commands.setup_key import upsert_rc_text
    if not rc_path.is_file():
        raise click.ClickException(f"{rc_path} does not exist (create it with a [{section}] section first)")
    upsert_rc_text(rc_path.read_text(), section, {f"SPACES_ACCESS_KEY{suffix}": "check"}, where=str(rc_path))
    data = spaces.create_bucket({"bucket": bucket, "region": region, "replace_keys": replace_key},
                                client=client) or {}
    if data.get("conflict"):
        raise click.ClickException(f"{data['conflict']} — keep using that key, or --replace-key")
    access, secret = data.get("access_key"), data.get("secret_key")
    if not access or not secret:
        raise click.ClickException(f"operations.do returned no key for {bucket}: {sorted(data)}")
    text = rc_path.read_text()
    text = upsert_rc_text(text, section, {
        f"SPACES_BUCKET{suffix}": data.get("bucket") or bucket,
        f"SPACES_REGION{suffix}": region,
        f"SPACES_ENDPOINT{suffix}": f"https://{region}.digitaloceanspaces.com",
        f"SPACES_ACCESS_KEY{suffix}": access,
        f"SPACES_SECRET_KEY{suffix}": secret,
    }, where=str(rc_path))
    rc_path.write_text(text)
    rc_path.chmod(0o600)
    click.echo(click.style("✓ ", fg="green") + f"{client}: bucket {data.get('bucket') or bucket} ({region}), "
               f"key {access} → [{section}] of {rc_path} (secret not shown)")
