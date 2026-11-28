"""Pure rules of the periodic demo reset (spec 003c RF-6, RF-11, RF-12; plan §6).

Everything is computed from the application's UTC clock with time-zone-aware values. Reset
slots are every instant `A + k × I` in UTC, where `A` is the anchor time of day on
1970-01-01 and `I` the interval.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from typing import Literal

ResetState = Literal["idle", "running", "retry_pending"]

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
_ANCHOR = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")


def parse_anchor(raw: str | None) -> int:
    """`DEMO_RESET_ANCHOR` as minutes after midnight UTC; unset is 00:00."""
    if raw is None:
        return 0
    match = _ANCHOR.fullmatch(raw)
    if match is None or not raw.isascii():
        raise ValueError("must be a UTC time of day written as HH:MM")
    return int(match.group(1)) * 60 + int(match.group(2))


def as_utc(value: datetime) -> datetime:
    """A naive value (SQLite) is read as UTC; an aware value is converted to UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def current_slot(now: datetime, anchor_minutes: int, interval_hours: int) -> datetime:
    """The latest slot at or before now."""
    anchor = EPOCH + timedelta(minutes=anchor_minutes)
    interval = timedelta(hours=interval_hours)
    return anchor + ((as_utc(now) - anchor) // interval) * interval


def next_slot(now: datetime, anchor_minutes: int, interval_hours: int) -> datetime:
    """The earliest slot strictly after now."""
    return current_slot(now, anchor_minutes, interval_hours) + timedelta(hours=interval_hours)


def is_due(last: datetime | None, current: datetime) -> bool:
    return last is None or last < current


def clock_moved_back(last: datetime | None, now: datetime) -> bool:
    """The stored slot is later than now (RF-11)."""
    return last is not None and last > now


def ceil_second(value: datetime) -> datetime:
    if value.microsecond:
        return value.replace(microsecond=0) + timedelta(seconds=1)
    return value


def next_reset_at(
    now: datetime,
    last: datetime | None,
    state: ResetState,
    retry_at: datetime | None,
    anchor_minutes: int,
    interval_hours: int,
) -> datetime:
    """`next_reset_at` for `GET /` in each reset state (RF-12)."""
    if state == "retry_pending" and retry_at is not None:
        return ceil_second(as_utc(retry_at))
    if state == "running" or is_due(last, current_slot(now, anchor_minutes, interval_hours)):
        return ceil_second(as_utc(now))
    return ceil_second(next_slot(now, anchor_minutes, interval_hours))


def format_utc(value: datetime) -> str:
    return as_utc(value).strftime("%Y-%m-%dT%H:%M:%SZ")


def demo_notice(interval_hours: int) -> str:
    unit = "hour" if interval_hours == 1 else "hours"
    return f"Demo data resets every {interval_hours} {unit}."


def is_write(method: str) -> bool:
    """A write request as defined in 003b: POST, PUT, PATCH or DELETE on any path."""
    return method.upper() in WRITE_METHODS
