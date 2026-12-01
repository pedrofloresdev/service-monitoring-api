"""Pure retention rules (spec 005 RF-1, RF-2, RF-9, RF-13; plan §3)."""

import logging
from datetime import UTC, datetime, timedelta, timezone

import pytest

from app.services.retention_rules import (
    DIGITS_MESSAGE,
    SKIP_LINE,
    Outcome,
    RunResult,
    budget_exhausted,
    cutoff,
    end_line,
    minimum_retention_days,
    require_digits,
    start_line,
)

CUT = datetime(2026, 10, 31, 12, 0, 0, 123456, tzinfo=UTC)


class TestMinimumRetention:
    @pytest.mark.parametrize(("threshold", "expected"), [(3, 4), (0, 1), (-1, 1), (29, 30)])
    def test_threshold_plus_one_and_never_below_one(self, threshold: int, expected: int) -> None:
        assert minimum_retention_days(threshold) == expected


class TestRequireDigits:
    @pytest.mark.parametrize("value", ["30", 30, "0", "3650"])
    def test_accepted(self, value: object) -> None:
        assert require_digits(value) == value

    @pytest.mark.parametrize("value", ["30.0", " 30", "30 ", "+30", "3_0", "-1", "", "1e3"])
    def test_rejected(self, value: str) -> None:
        with pytest.raises(ValueError, match=f"^{DIGITS_MESSAGE}$"):
            require_digits(value)

    def test_message(self) -> None:
        assert DIGITS_MESSAGE == "must be a whole number written with decimal digits only"

    def test_bools_and_floats_rejected(self) -> None:
        for value in (True, 30.0):
            with pytest.raises(ValueError):
                require_digits(value)


class TestCutoff:
    def test_subtracts_whole_days_in_utc(self) -> None:
        now = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
        assert cutoff(now, 30) == datetime(2026, 10, 31, 12, 0, tzinfo=UTC)

    def test_other_offsets_are_converted_to_utc(self) -> None:
        now = datetime(2026, 11, 30, 6, 0, tzinfo=timezone(timedelta(hours=-6)))
        result = cutoff(now, 1)
        assert result == datetime(2026, 11, 29, 12, 0, tzinfo=UTC)
        assert result.tzinfo == UTC

    def test_naive_time_is_rejected(self) -> None:
        with pytest.raises(ValueError, match="aware"):
            cutoff(datetime(2026, 11, 30, 12, 0), 30)


class TestBudget:
    def test_below_at_and_above_the_interval(self) -> None:
        assert not budget_exhausted(100.0, 3699.9, 3600)
        assert budget_exhausted(100.0, 3700.0, 3600)
        assert budget_exhausted(100.0, 3800.0, 3600)


class TestLines:
    def test_start_line(self) -> None:
        assert start_line(CUT) == "Metrics cleanup started: cutoff=2026-10-31T12:00:00Z"

    @pytest.mark.parametrize(
        ("outcome", "word"),
        [
            (Outcome.COMPLETED, "completed"),
            (Outcome.STOPPED_EARLY, "stopped early"),
            (Outcome.STOPPED, "stopped"),
        ],
    )
    def test_info_end_lines(self, outcome: Outcome, word: str) -> None:
        level, line = end_line(RunResult(outcome, 1234, CUT, 12.34))
        assert level == logging.INFO
        assert line == (
            f"Metrics cleanup {word}: deleted=1234 cutoff=2026-10-31T12:00:00Z duration=12.3s"
        )

    def test_zero_deleted(self) -> None:
        _, line = end_line(RunResult(Outcome.COMPLETED, 0, CUT, 0.04))
        assert (
            line == "Metrics cleanup completed: deleted=0 cutoff=2026-10-31T12:00:00Z duration=0.0s"
        )

    def test_failed_line_has_the_error_type_only(self) -> None:
        level, line = end_line(RunResult(Outcome.FAILED, 2000, CUT, 1.0, "OperationalError"))
        assert level == logging.WARNING
        assert line == (
            "Metrics cleanup failed: deleted=2000 cutoff=2026-10-31T12:00:00Z duration=1.0s "
            "error=OperationalError"
        )

    def test_skip_line(self) -> None:
        assert SKIP_LINE == "Metrics cleanup skipped: another process is running one"
