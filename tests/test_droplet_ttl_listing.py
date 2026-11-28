"""`operationsdo droplet list` must show AGE and the TTL deadline, because the bill is made of those.

An ephemeral fleet's expensive failure is not a crash, it is an ORPHAN: a box whose owner forgot
it, charging by the hour. ads.example's dataset harvests lost 459 machine-hours to exactly that
shape. The deadline lives in a TAG rather than in any database, so the provider inventory alone can
answer "is anything billing that should not be" even when whatever created the droplet has lost its
records entirely — which is precisely the situation where a droplet goes unnoticed.

The listing used to print name/size/region/ip/status, none of which answers that question.
"""

import time

from click.testing import CliRunner

from operations.commands import droplets


NOW = int(time.time())


def _droplet(name, *, tags=(), hours_old=2, ttl_in_hours=None, prefix="dsttl"):
    tags = list(tags)
    if ttl_in_hours is not None:
        tags.append(f"{prefix}:{NOW + int(ttl_in_hours * 3600)}")
    return {
        "id": abs(hash(name)) % 10**9,
        "name": name,
        "size_slug": "s-2vcpu-4gb",
        "region": {"slug": "fra1"},
        "status": "active",
        "tags": tags,
        "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                    time.gmtime(NOW - int(hours_old * 3600))),
        "networks": {"v4": [{"type": "public", "ip_address": "10.0.0.1"}]},
    }


class FakeClient:
    def __init__(self, droplets_):
        self._droplets = droplets_
        self.deleted = []

    def paginate(self, path, key):
        return self._droplets

    def delete(self, path):
        self.deleted.append(path)


def _run(monkeypatch, droplets_, args=()):
    monkeypatch.setattr(droplets, "client_from_ctx", lambda ctx: FakeClient(droplets_))
    return CliRunner().invoke(droplets.droplet_group, ["list", *args], obj={})


# ---- the deadline helper, which the reaper shares -----------------------------------------

def test_the_deadline_is_read_off_the_tag():
    d = _droplet("ds-travel", ttl_in_hours=5)
    assert droplets._deadline(d, "dsttl") == NOW + 5 * 3600


def test_a_droplet_with_no_deadline_tag_has_none():
    assert droplets._deadline(_droplet("plain"), "dsttl") is None


def test_a_malformed_deadline_is_none_rather_than_a_crash():
    """A hand-edited tag must not take down the one command that finds orphans."""
    d = _droplet("ds-broken", tags=["dsttl:not-a-number"])
    assert droplets._deadline(d, "dsttl") is None


# ---- the listing ---------------------------------------------------------------------------

def test_age_and_ttl_are_shown(monkeypatch):
    r = _run(monkeypatch, [_droplet("ds-mechanics", hours_old=70, ttl_in_hours=2)])
    assert r.exit_code == 0, r.output
    assert "AGE" in r.output and "TTL" in r.output
    assert "70h" in r.output
    assert "2h" in r.output


def test_an_overdue_droplet_is_counted_and_points_at_the_reaper(monkeypatch):
    """The only urgent reading: something is billing past its deadline, right now."""
    r = _run(monkeypatch, [_droplet("ds-doctors", hours_old=153, ttl_in_hours=-9)])
    assert "OVERDUE" in r.output
    assert "-9h" in r.output
    assert "reap" in r.output, "it must say what to do about it"


def test_a_droplet_inside_its_deadline_is_not_overdue(monkeypatch):
    r = _run(monkeypatch, [_droplet("ds-travel", ttl_in_hours=10)])
    assert "OVERDUE" not in r.output


def test_a_droplet_with_no_deadline_is_not_overdue(monkeypatch):
    """No tag means nobody promised an end — it is not evidence of a problem."""
    r = _run(monkeypatch, [_droplet("app-prod")])
    assert "OVERDUE" not in r.output
    assert "app-prod" in r.output


def test_the_tag_filter_narrows_the_listing(monkeypatch):
    rows = [_droplet("ds-travel", tags=["dataset-harvest"], ttl_in_hours=4),
            _droplet("adsapp-prod")]
    r = _run(monkeypatch, rows, args=["--tag", "dataset-harvest"])
    assert "ds-travel" in r.output
    assert "adsapp-prod" not in r.output
    assert "1 droplet(s)" in r.output


def test_a_custom_ttl_prefix_is_honoured(monkeypatch):
    r = _run(monkeypatch, [_droplet("x", ttl_in_hours=-3, prefix="ttl")],
             args=["--ttl-tag-prefix", "ttl"])
    assert "OVERDUE" in r.output
