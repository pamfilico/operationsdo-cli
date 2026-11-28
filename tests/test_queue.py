"""Tests for `operationsdo queue` — duration parsing and the export document."""

import pytest
import click

from operations.commands.queue import parse_duration_days


class TestParseDuration:
    @pytest.mark.parametrize("value,expected", [
        ("5d", 5.0), ("5", 5.0), ("1d", 1.0),
        ("24h", 1.0), ("36h", 1.5), ("12h", 0.5),
        ("1w", 7.0), ("2w", 14.0), ("1m", 30.0),
        ("0.5d", 0.5), (" 5d ", 5.0), ("5D", 5.0),
    ])
    def test_units(self, value, expected):
        assert parse_duration_days(value) == pytest.approx(expected)

    @pytest.mark.parametrize("value", ["", "abc", "5y", "-3d", "0", "0d", "d", None])
    def test_rejects_nonsense(self, value):
        # A bare number reads as days; anything that is not a duration must
        # RAISE rather than default, because a silently wrong window would
        # export the wrong entries and look like it worked.
        with pytest.raises(click.BadParameter):
            parse_duration_days(value)

    def test_hours_are_not_days(self):
        """The reason units exist: 36h must not be read as 36 days."""
        assert parse_duration_days("36h") < parse_duration_days("2d")
