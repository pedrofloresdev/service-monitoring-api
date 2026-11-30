"""Metrics retention settings (spec 005 RF-1, RF-2; plan §2)."""

import logging
from typing import Any

import pytest
from pydantic import ValidationError

from app import serve
from app.core.config import Settings

DB = {"DATABASE_URL": "sqlite://"}

INTS = {
    "METRICS_RETENTION_DAYS": (30, 4, 3650),
    "METRICS_CLEANUP_INTERVAL_MINUTES": (60, 5, 1440),
    "METRICS_CLEANUP_BATCH_SIZE": (1000, 100, 100000),
    "METRICS_CLEANUP_STATEMENT_TIMEOUT_SECONDS": (30, 1, 300),
}


def build(**values: Any) -> Settings:
    return Settings(_env_file=None, **{**DB, **values})


def errors(**values: Any) -> list[tuple[str, str]]:
    with pytest.raises(ValidationError) as info:
        build(**values)
    return [(".".join(str(p) for p in e["loc"]), e["msg"]) for e in info.value.errors()]


def test_defaults() -> None:
    settings = build()
    assert settings.METRICS_RETENTION_DAYS == 30
    assert settings.METRICS_CLEANUP_INTERVAL_MINUTES == 60
    assert settings.METRICS_CLEANUP_BATCH_SIZE == 1000
    assert settings.METRICS_CLEANUP_BATCH_PAUSE_SECONDS == 0.1
    assert settings.METRICS_CLEANUP_STATEMENT_TIMEOUT_SECONDS == 30


@pytest.mark.parametrize("name", INTS)
def test_whole_number_bounds(name: str) -> None:
    _, low, high = INTS[name]
    assert getattr(build(**{name: str(low)}), name) == low
    assert getattr(build(**{name: str(high)}), name) == high
    assert [loc for loc, _ in errors(**{name: str(low - 1)})] == [name]
    assert [loc for loc, _ in errors(**{name: str(high + 1)})] == [name]


@pytest.mark.parametrize("name", INTS)
@pytest.mark.parametrize("raw", ["30.0", " 30", "+30", "3_0", "-5", "abc"])
def test_whole_numbers_are_decimal_digits_only(name: str, raw: str) -> None:
    [(loc, message)] = errors(**{name: raw})
    assert loc == name
    assert message.endswith("must be a whole number written with decimal digits only")


def test_pause_bounds() -> None:
    assert build(METRICS_CLEANUP_BATCH_PAUSE_SECONDS="0").METRICS_CLEANUP_BATCH_PAUSE_SECONDS == 0
    assert build(METRICS_CLEANUP_BATCH_PAUSE_SECONDS="10").METRICS_CLEANUP_BATCH_PAUSE_SECONDS == 10
    assert (
        build(METRICS_CLEANUP_BATCH_PAUSE_SECONDS="2.5").METRICS_CLEANUP_BATCH_PAUSE_SECONDS == 2.5
    )
    for raw in ("-0.1", "10.01", "nan", "inf", "-inf", "x"):
        assert [loc for loc, _ in errors(METRICS_CLEANUP_BATCH_PAUSE_SECONDS=raw)] == [
            "METRICS_CLEANUP_BATCH_PAUSE_SECONDS"
        ]


class TestMinimumRetention:
    def test_below_threshold_plus_one_names_both_settings(self) -> None:
        [(loc, message)] = errors(METRICS_RETENTION_DAYS="3")
        assert loc == "METRICS_RETENTION_DAYS"
        assert "FAIL_THRESHOLD + 1 (4)" in message

    def test_threshold_plus_one_is_accepted(self) -> None:
        assert build(METRICS_RETENTION_DAYS="4").METRICS_RETENTION_DAYS == 4

    def test_a_high_threshold_needs_a_longer_retention(self) -> None:
        [(loc, message)] = errors(FAIL_THRESHOLD="30")
        assert loc == "METRICS_RETENTION_DAYS" and "(31)" in message
        assert build(FAIL_THRESHOLD="30", METRICS_RETENTION_DAYS="31").METRICS_RETENTION_DAYS == 31

    def test_a_threshold_below_one_allows_one_day(self) -> None:
        assert build(FAIL_THRESHOLD="0", METRICS_RETENTION_DAYS="1").METRICS_RETENTION_DAYS == 1

    def test_an_invalid_threshold_is_reported_alone(self) -> None:
        assert [loc for loc, _ in errors(FAIL_THRESHOLD="x", METRICS_RETENTION_DAYS="2")] == [
            "FAIL_THRESHOLD"
        ]


def test_start_command_refuses_with_one_line_per_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("DATABASE_URL", "sqlite://")
    monkeypatch.setenv("METRICS_RETENTION_DAYS", "30.0")
    monkeypatch.setenv("METRICS_CLEANUP_BATCH_SIZE", "5")
    monkeypatch.chdir("/")  # no .env file
    calls: list[str] = []

    def never(*args: Any, **kwargs: Any) -> int:
        calls.append("called")
        return 0

    with caplog.at_level(logging.ERROR):
        assert serve.main(migrate=never, run_server=never) == 1
    [message] = [r.getMessage() for r in caplog.records if r.levelno == logging.ERROR]
    lines = message.splitlines()
    assert lines[0] == "Invalid settings:"
    assert len(lines) == 3
    assert any(line.startswith("  - METRICS_RETENTION_DAYS: ") for line in lines)
    assert any(line.startswith("  - METRICS_CLEANUP_BATCH_SIZE: ") for line in lines)
    assert calls == []
