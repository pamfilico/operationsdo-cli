"""Tests for `operations.monitoring` — the DO Monitoring API time-series helpers.

The parsing here is the part that has to be right without a live account to
check against, so these cover the awkward shapes DigitalOcean actually returns:
CPU split by mode, NaN gaps where a scrape was missed, and string-encoded values.
"""

import pytest

from operations import monitoring
from operations.monitoring import MonitoringError


def matrix(*series):
    """Build a Prometheus range-query result the way DigitalOcean sends it."""
    return [{"metric": labels, "values": [[ts, str(v)] for ts, v in points]}
            for labels, points in series]


# ── time windows ────────────────────────────────────────────────────────────────
@pytest.mark.parametrize("text,seconds", [
    ("30m", 1800), ("6h", 21600), ("2d", 172800), ("1w", 604800),
    ("2", 7200),  # a bare number is hours — what people type from an alert email
])
def test_window_parses(text, seconds):
    assert monitoring.parse_window(text) == seconds


@pytest.mark.parametrize("text", ["", "soon", "-3h", "0h", "10y", "h"])
def test_bad_window_is_rejected(text):
    with pytest.raises(MonitoringError):
        monitoring.parse_window(text)


def test_window_beyond_retention_is_refused():
    with pytest.raises(MonitoringError, match="30 days"):
        monitoring.parse_window("60d")


# ── series extraction ───────────────────────────────────────────────────────────
def test_values_are_parsed_from_strings():
    result = matrix(({"mode": "user"}, [(100, 1.5), (200, 2.5)]))
    assert monitoring.series_values(result[0]) == [(100, 1.5), (200, 2.5)]


def test_nan_samples_are_dropped_not_zeroed():
    """A missed scrape is a gap. Plotting it as 0 would invent an idle period."""
    series = {"metric": {}, "values": [[100, "5.0"], [200, "NaN"], [300, "7.0"]]}
    assert monitoring.series_values(series) == [(100, 5.0), (300, 7.0)]


def test_malformed_samples_are_skipped():
    series = {"metric": {}, "values": [[100, "5.0"], [200], [300, "oops"], [400, "1.0"]]}
    assert monitoring.series_values(series) == [(100, 5.0), (400, 1.0)]


def test_series_for_matches_on_labels():
    result = matrix(({"mode": "idle"}, [(1, 90.0)]), ({"mode": "user"}, [(1, 8.0)]))
    assert monitoring.series_for(result, mode="user") == [(1, 8.0)]
    assert monitoring.series_for(result, mode="steal") == []


# ── CPU: busy is 100 - idle ─────────────────────────────────────────────────────
def test_cpu_busy_is_the_complement_of_idle():
    result = matrix(
        ({"mode": "idle"}, [(1, 90.0), (2, 10.0)]),
        ({"mode": "user"}, [(1, 8.0), (2, 80.0)]),
    )
    assert monitoring.cpu_busy_series(result) == [(1, 10.0), (2, 90.0)]


def test_cpu_busy_counts_iowait_and_steal_as_busy():
    """iowait is time your work is not getting done, so it belongs in 'busy'."""
    result = matrix(({"mode": "idle"}, [(1, 40.0)]))
    assert monitoring.cpu_busy_series(result) == [(1, 60.0)]


def test_cpu_busy_sums_modes_when_idle_is_absent():
    result = matrix(
        ({"mode": "user"}, [(1, 30.0)]),
        ({"mode": "system"}, [(1, 12.0)]),
    )
    assert monitoring.cpu_busy_series(result) == [(1, 42.0)]


def test_cpu_busy_handles_a_single_unlabelled_series():
    assert monitoring.cpu_busy_series(matrix(({}, [(1, 55.0)]))) == [(1, 55.0)]


def test_cpu_busy_never_goes_negative():
    assert monitoring.cpu_busy_series(matrix(({"mode": "idle"}, [(1, 101.0)]))) == [(1, 0.0)]


def test_cpu_busy_of_nothing_is_empty():
    assert monitoring.cpu_busy_series([]) == []


# ── summary ─────────────────────────────────────────────────────────────────────
def test_summary_reports_the_peak_and_when_it_happened():
    stats = monitoring.summarise([(100, 5.0), (200, 91.0), (300, 7.0)])
    assert stats["max"] == 91.0
    assert stats["peak_at"] == 200          # the timestamp to match against the email
    assert stats["last"] == 7.0
    assert stats["min"] == 5.0
    assert stats["points"] == 3
    assert stats["mean"] == pytest.approx(34.333, abs=0.01)


def test_summary_of_nothing_is_none():
    assert monitoring.summarise([]) is None


# ── sparkline ───────────────────────────────────────────────────────────────────
def test_sparkline_keeps_the_spike_when_downsampling():
    """Bucketing by max, not mean — a graph that averages spikes away is a lie.

    One 100% sample hidden in 200 idle ones must still reach full height.
    """
    points = [(i, 0.0) for i in range(200)]
    points[137] = (137, 100.0)
    spark = monitoring.sparkline(points, width=20, floor=0, ceiling=100)
    assert len(spark) == 20
    assert "█" in spark


def test_sparkline_pins_the_scale_for_percentages():
    """A quiet cluster should look quiet, not be autoscaled to full height."""
    flat = [(i, 2.0) for i in range(10)]
    assert set(monitoring.sparkline(flat, floor=0, ceiling=100)) == {"▁"}


def test_sparkline_of_nothing_is_empty():
    assert monitoring.sparkline([]) == ""


def test_sparkline_of_one_flat_value_does_not_divide_by_zero():
    assert monitoring.sparkline([(1, 5.0), (2, 5.0)]) == "▁▁"


# ── fetch ───────────────────────────────────────────────────────────────────────
class FakeClient:
    def __init__(self, body):
        self.body = body
        self.calls = []

    def get(self, path, params=None):
        self.calls.append((path, params))
        return self.body


def test_fetch_asks_for_the_right_window():
    client = FakeClient({"status": "success", "data": {"result": matrix(({}, [(1, 2.0)]))}})
    monitoring.fetch(client, "database", "cpu", "abc-123", 3600)
    path, params = client.calls[0]
    assert path == "/monitoring/metrics/database/cpu"
    assert params["host_id"] == "abc-123"
    assert int(params["end"]) - int(params["start"]) == 3600


def test_fetch_returns_empty_when_there_is_no_data():
    """A cluster created ten minutes ago has no history. That is not an error."""
    assert monitoring.fetch(FakeClient({"status": "success", "data": {}}),
                            "database", "cpu", "x", 60) == []


def test_fetch_raises_on_a_failed_status():
    with pytest.raises(MonitoringError):
        monitoring.fetch(FakeClient({"status": "error"}), "database", "cpu", "x", 60)


def test_collect_history_uses_busy_for_cpu_and_raw_for_others():
    class MultiClient:
        def get(self, path, params=None):
            if path.endswith("/cpu"):
                return {"status": "success",
                        "data": {"result": matrix(({"mode": "idle"}, [(1, 75.0)]))}}
            return {"status": "success", "data": {"result": matrix(({}, [(1, 42.0)]))}}

    collected = monitoring.collect_history(MultiClient(), "id", ["cpu", "memory_utilization"], 60)
    assert collected["cpu"] == [(1, 25.0)]
    assert collected["memory_utilization"] == [(1, 42.0)]


def test_percentage_metrics_are_recognised():
    assert monitoring.is_percentage("cpu")
    assert monitoring.is_percentage("memory_utilization")
    assert not monitoring.is_percentage("load_1")
