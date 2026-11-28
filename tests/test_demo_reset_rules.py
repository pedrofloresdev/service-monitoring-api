"""Pure reset rules (spec 003c RF-6, RF-11, RF-12; Definitions)."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.services.demo_reset_rules import (
    as_utc,
    ceil_second,
    clock_moved_back,
    current_slot,
    demo_notice,
    format_utc,
    is_due,
    is_write,
    next_reset_at,
    next_slot,
    parse_anchor,
)


def utc(
    year: int, month: int, day: int, hour: int = 0, minute: int = 0, second: int = 0
) -> datetime:
    return datetime(year, month, day, hour, minute, second, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Anchor
# ---------------------------------------------------------------------------


class TestAnchor:
    @pytest.mark.parametrize(
        ("raw", "minutes"), [(None, 0), ("00:00", 0), ("07:30", 450), ("23:59", 1439)]
    )
    def test_valid(self, raw: str | None, minutes: int) -> None:
        assert parse_anchor(raw) == minutes

    @pytest.mark.parametrize(
        "raw", ["", "24:00", "7:00", "07:0", "07:00 ", " 07:00", "07:60", "0700", "07.00", "٠٧:٠٠"]
    )
    def test_invalid(self, raw: str) -> None:
        with pytest.raises(ValueError, match="^must be a UTC time of day written as HH:MM$"):
            parse_anchor(raw)


# ---------------------------------------------------------------------------
# Slots
# ---------------------------------------------------------------------------


class TestSlots:
    def test_defaults_give_a_slot_every_day_at_midnight(self) -> None:
        now = utc(2026, 11, 28, 15, 0)
        assert current_slot(now, 0, 24) == utc(2026, 11, 28)
        assert next_slot(now, 0, 24) == utc(2026, 11, 29)

    def test_anchor(self) -> None:
        now = utc(2026, 11, 28, 3, 0)
        assert current_slot(now, 450, 24) == utc(2026, 11, 27, 7, 30)
        assert next_slot(now, 450, 24) == utc(2026, 11, 28, 7, 30)

    def test_exactly_on_a_slot(self) -> None:
        now = utc(2026, 11, 28)
        assert current_slot(now, 0, 24) == now
        assert next_slot(now, 0, 24) == utc(2026, 11, 29)  # strictly after now

    def test_interval_that_does_not_divide_24_drifts(self) -> None:
        now = utc(1970, 1, 1, 22, 0)
        assert current_slot(now, 0, 5) == utc(1970, 1, 1, 20, 0)
        assert next_slot(now, 0, 5) == utc(1970, 1, 2, 1, 0)  # 01:00, not 00:00

    def test_a_week_lands_on_thursdays(self) -> None:
        slot = current_slot(utc(2026, 11, 28, 12, 0), 0, 168)
        assert slot.weekday() == 3 and slot == utc(2026, 11, 26)

    def test_before_the_anchor_on_the_epoch_day(self) -> None:
        assert current_slot(utc(1970, 1, 1, 3, 0), 360, 24) == utc(1969, 12, 31, 6, 0)

    def test_non_utc_input_is_handled(self) -> None:
        mexico = timezone(timedelta(hours=-6))
        now = datetime(2026, 11, 28, 20, 0, tzinfo=mexico)  # 02:00 UTC on the 29th
        assert current_slot(now, 0, 24) == utc(2026, 11, 29)

    def test_slot_is_always_utc(self) -> None:
        assert current_slot(utc(2026, 11, 28, 15), 0, 24).tzinfo == UTC


class TestDue:
    def test_empty_is_due(self) -> None:
        assert is_due(None, utc(2026, 11, 28))

    def test_earlier_is_due(self) -> None:
        assert is_due(utc(2026, 11, 27), utc(2026, 11, 28))

    def test_equal_is_not_due(self) -> None:
        assert not is_due(utc(2026, 11, 28), utc(2026, 11, 28))

    def test_clock_moved_back(self) -> None:
        now = utc(2026, 11, 28, 12)
        assert clock_moved_back(utc(2026, 11, 29), now)
        assert not clock_moved_back(utc(2026, 11, 28), now)
        assert not clock_moved_back(None, now)


class TestAsUtc:
    def test_naive_is_read_as_utc(self) -> None:
        assert as_utc(datetime(2026, 11, 28, 1, 2)) == utc(2026, 11, 28, 1, 2)

    def test_aware_is_converted(self) -> None:
        value = datetime(2026, 11, 28, 18, 0, tzinfo=timezone(timedelta(hours=-6)))
        converted = as_utc(value)
        assert converted == utc(2026, 11, 29) and converted.tzinfo == UTC


# ---------------------------------------------------------------------------
# RF-12: the notice
# ---------------------------------------------------------------------------


class TestNotice:
    @pytest.mark.parametrize(
        ("hours", "text"),
        [(1, "Demo data resets every 1 hour."), (24, "Demo data resets every 24 hours.")],
    )
    def test_demo_notice(self, hours: int, text: str) -> None:
        assert demo_notice(hours) == text

    def test_ceil_second(self) -> None:
        assert ceil_second(utc(2026, 11, 28, 1, 2, 3)) == utc(2026, 11, 28, 1, 2, 3)
        value = datetime(2026, 11, 28, 1, 2, 3, 1, tzinfo=UTC)
        assert ceil_second(value) == utc(2026, 11, 28, 1, 2, 4)

    def test_format_utc(self) -> None:
        assert format_utc(utc(2026, 11, 29)) == "2026-11-29T00:00:00Z"

    def test_idle_shows_the_next_slot(self) -> None:
        now = utc(2026, 11, 28, 15)
        assert next_reset_at(now, utc(2026, 11, 28), "idle", None, 0, 24) == utc(2026, 11, 29)

    @pytest.mark.parametrize("last", [None, datetime(2026, 11, 27, tzinfo=UTC)])
    def test_due_shows_now_rounded_up(self, last: datetime | None) -> None:
        now = datetime(2026, 11, 28, 15, 0, 0, 250000, tzinfo=UTC)
        assert next_reset_at(now, last, "idle", None, 0, 24) == utc(2026, 11, 28, 15, 0, 1)

    def test_running_shows_now(self) -> None:
        now = utc(2026, 11, 28, 15)
        assert next_reset_at(now, utc(2026, 11, 28), "running", None, 0, 24) == now

    def test_retry_pending_shows_the_retry_time(self) -> None:
        now = utc(2026, 11, 28, 15)
        retry = datetime(2026, 11, 28, 15, 10, 0, 1, tzinfo=UTC)
        assert next_reset_at(now, None, "retry_pending", retry, 0, 24) == utc(
            2026, 11, 28, 15, 10, 1
        )


@pytest.mark.parametrize(
    ("method", "expected"),
    [
        ("POST", True),
        ("put", True),
        ("PATCH", True),
        ("DELETE", True),
        ("GET", False),
        ("HEAD", False),
        ("OPTIONS", False),
    ],
)
def test_is_write(method: str, expected: bool) -> None:
    assert is_write(method) is expected
