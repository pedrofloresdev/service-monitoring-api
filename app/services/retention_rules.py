"""Pure rules for metrics retention (spec 005; plan §3). No I/O, no clock reads."""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum

from app.services.demo_reset_rules import format_utc

DIGITS_MESSAGE = "must be a whole number written with decimal digits only"
SKIP_LINE = "Metrics cleanup skipped: another process is running one"

_DIGITS = re.compile(r"[0-9]+")


class Outcome(Enum):
    COMPLETED = "completed"
    STOPPED_EARLY = "stopped early"
    STOPPED = "stopped"
    FAILED = "failed"


@dataclass(frozen=True)
class RunResult:
    outcome: Outcome
    deleted: int
    cutoff: datetime
    duration_seconds: float
    error_type: str | None = None


def minimum_retention_days(fail_threshold: int) -> int:
    """RF-1: FAIL_THRESHOLD + 1 days, and never less than one day."""
    return max(1, fail_threshold + 1)


def require_digits(value: object) -> object:
    """RF-2: an int, or a string of decimal digits only (pydantic alone accepts "30.0")."""
    if isinstance(value, bool):
        raise ValueError(DIGITS_MESSAGE)
    if isinstance(value, int):
        return value
    if isinstance(value, str) and _DIGITS.fullmatch(value):
        return value
    raise ValueError(DIGITS_MESSAGE)


def cutoff(now: datetime, days: int) -> datetime:
    """The cutoff of a run starting at `now` (an aware time), in UTC."""
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("now must be an aware datetime")
    return now.astimezone(UTC) - timedelta(days=days)


def budget_exhausted(started: float, now: float, interval_seconds: float) -> bool:
    """RF-9: a run starts no batch once it has run for one cleanup interval (monotonic s)."""
    return now - started >= interval_seconds


def start_line(cut: datetime) -> str:
    return f"Metrics cleanup started: cutoff={format_utc(cut)}"


def end_line(result: RunResult) -> tuple[int, str]:
    """RF-13: INFO unless the run failed; a failure names the error's type only."""
    line = (
        f"Metrics cleanup {result.outcome.value}: deleted={result.deleted} "
        f"cutoff={format_utc(result.cutoff)} duration={result.duration_seconds:.1f}s"
    )
    if result.outcome is Outcome.FAILED:
        return logging.WARNING, f"{line} error={result.error_type}"
    return logging.INFO, line
