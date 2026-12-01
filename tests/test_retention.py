"""The cleanup run on SQLite (spec 005 RF-5, RF-6, RF-9 to RF-13; plan §4)."""

import logging
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.db.models.metrics import Metric
from app.db.models.services import Service
from app.services import retention
from app.services.retention import CleanupConfig, config_from_settings, run_cleanup
from app.services.retention_rules import Outcome

NOW = datetime(2026, 11, 30, 12, 0, tzinfo=UTC)
CUT = NOW - timedelta(days=30)
SECRET = "postgresql://user:hunter2@db.internal/x"


@pytest.fixture
def engine() -> Iterator[Engine]:
    eng = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=eng)
    yield eng
    eng.dispose()


def config(**overrides: Any) -> CleanupConfig:
    values: dict[str, Any] = {
        "retention_days": 30,
        "interval_seconds": 3600.0,
        "batch_size": 100,
        "pause_seconds": 0.1,
        "statement_timeout_seconds": 30,
    }
    return CleanupConfig(**{**values, **overrides})


class Clock:
    """Monotonic seconds; each wait (pause) advances it."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.waits: list[float] = []

    def __call__(self) -> float:
        return self.now

    def wait(self, seconds: float) -> bool:
        self.waits.append(seconds)
        self.now += seconds
        return False


def add_services(engine: Engine) -> dict[str, int]:
    with Session(engine) as db:
        services = {
            "active": Service(name="a", url="https://a.test/", origin="ordinary"),
            "paused": Service(name="p", url="https://p.test/", origin="ordinary", is_active=False),
            "seeded": Service(name="s", url="https://s.test/", origin="seeded"),
            "visitor": Service(name="v", url="https://v.test/", origin="visitor"),
        }
        db.add_all(services.values())
        db.commit()
        return {key: svc.id for key, svc in services.items()}


def add_checks(engine: Engine, service_id: int, times: list[datetime]) -> None:
    with Session(engine) as db:
        db.add_all(Metric(service_id=service_id, status="UP", checked_at=t) for t in times)
        db.commit()


def count(engine: Engine) -> int:
    with Session(engine) as db:
        return int(db.scalar(select(func.count()).select_from(Metric)) or 0)


def run(engine: Engine, cfg: CleanupConfig, mono: Clock, **kwargs: Any) -> Any:
    options: dict[str, Any] = {
        "clock": lambda: NOW,
        "monotonic": mono,
        "stopped": lambda: False,
        "wait": mono.wait,
    }
    return run_cleanup(engine, cfg, **{**options, **kwargs})


def messages(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    return [(r.levelno, r.getMessage()) for r in caplog.records if r.name == retention.__name__]


def test_config_from_settings() -> None:
    from app.core.config import Settings

    settings = Settings(
        _env_file=None, DATABASE_URL="sqlite://", METRICS_CLEANUP_INTERVAL_MINUTES="5"
    )
    assert config_from_settings(settings) == CleanupConfig(30, 300.0, 1000, 0.1, 30)


class TestDeletion:
    def test_expired_checks_of_every_kind_of_service_go_and_newer_ones_stay(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        ids = add_services(engine)
        old = [CUT - timedelta(days=1), CUT - timedelta(seconds=1)]
        new = [CUT + timedelta(seconds=1), NOW]
        for service_id in ids.values():
            add_checks(engine, service_id, old + new)
        clock = Clock()
        with caplog.at_level(logging.INFO):
            result = run(engine, config(), clock)
        assert result.outcome is Outcome.COMPLETED and result.deleted == 8
        assert result.cutoff == CUT
        with Session(engine) as db:
            kept = db.scalars(select(Metric.checked_at)).all()
            assert len(kept) == 8
            assert all(t.replace(tzinfo=UTC) > CUT for t in kept)
            assert db.scalar(select(func.count()).select_from(Service)) == 4
        assert messages(caplog) == [
            (logging.INFO, "Metrics cleanup started: cutoff=2026-10-31T12:00:00Z"),
            (
                logging.INFO,
                "Metrics cleanup completed: deleted=8 cutoff=2026-10-31T12:00:00Z duration=0.0s",
            ),
        ]

    def test_batches_of_the_configured_size_with_a_pause_after_each_full_batch(
        self, engine: Engine
    ) -> None:
        ids = add_services(engine)
        add_checks(engine, ids["active"], [CUT - timedelta(minutes=m + 1) for m in range(250)])
        clock = Clock()
        sizes: list[int] = []
        real = retention.delete_batch

        def spy(*args: Any) -> int:
            sizes.append(real(*args))
            return sizes[-1]

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(retention, "delete_batch", spy)
            result = run(engine, config(batch_size=100, pause_seconds=0.5), clock)
        assert sizes == [100, 100, 50]
        assert clock.waits == [0.5, 0.5]
        assert result.outcome is Outcome.COMPLETED and result.deleted == 250
        assert count(engine) == 0

    def test_nothing_expired_is_one_delete_and_logs_zero(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        ids = add_services(engine)
        add_checks(engine, ids["active"], [NOW])
        clock = Clock()
        with caplog.at_level(logging.INFO):
            result = run(engine, config(), clock)
        assert result.outcome is Outcome.COMPLETED and result.deleted == 0
        assert clock.waits == []
        assert "deleted=0" in messages(caplog)[-1][1]
        assert count(engine) == 1


class TestEndings:
    def test_budget_gives_stopped_early(self, engine: Engine) -> None:
        ids = add_services(engine)
        add_checks(engine, ids["active"], [CUT - timedelta(minutes=m + 1) for m in range(500)])
        clock = Clock()
        result = run(
            engine, config(batch_size=100, pause_seconds=1000.0, interval_seconds=1500.0), clock
        )
        # two full batches (pauses at 1000 and 2000 s past start) -> budget reached before the third
        assert result.outcome is Outcome.STOPPED_EARLY and result.deleted == 200
        assert count(engine) == 300

    def test_stop_before_a_batch(self, engine: Engine) -> None:
        ids = add_services(engine)
        add_checks(engine, ids["active"], [CUT - timedelta(days=1)])
        result = run(engine, config(), Clock(), stopped=lambda: True)
        assert result.outcome is Outcome.STOPPED and result.deleted == 0
        assert count(engine) == 1

    def test_stop_during_the_pause(self, engine: Engine) -> None:
        ids = add_services(engine)
        add_checks(engine, ids["active"], [CUT - timedelta(minutes=m + 1) for m in range(150)])
        result = run(engine, config(batch_size=100), Clock(), wait=lambda s: True)
        assert result.outcome is Outcome.STOPPED and result.deleted == 100

    def test_failure_logs_the_error_type_and_never_its_message(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        add_services(engine)

        def broken(*args: Any) -> int:
            raise OperationalError("DELETE", {}, Exception(f"could not connect to {SECRET}"))

        with pytest.MonkeyPatch.context() as mp, caplog.at_level(logging.INFO):
            mp.setattr(retention, "delete_batch", broken)
            result = run(engine, config(), Clock())
        assert result.outcome is Outcome.FAILED and result.error_type == "OperationalError"
        level, line = messages(caplog)[-1]
        assert level == logging.WARNING
        assert line.startswith("Metrics cleanup failed: deleted=0 ")
        assert line.endswith("error=OperationalError")
        assert all("hunter2" not in r.getMessage() for r in caplog.records)

    def test_a_connection_that_cannot_open_is_a_failed_run(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        class NoConnection:
            def connect(self) -> Any:
                raise OperationalError("connect", {}, Exception(SECRET))

        with caplog.at_level(logging.INFO):
            result = run(NoConnection(), config(), Clock())  # type: ignore[arg-type]
        assert result.outcome is Outcome.FAILED and result.cutoff == CUT
        [(level, line)] = messages(caplog)
        assert level == logging.WARNING and "hunter2" not in line


class TestResetTurn:
    def test_waits_while_a_reset_holds_the_turn_and_counts_it_in_the_budget(
        self, engine: Engine
    ) -> None:
        ids = add_services(engine)
        add_checks(engine, ids["active"], [CUT - timedelta(days=1)])
        turn = threading.Lock()
        turn.acquire()
        clock = Clock()
        attempts: list[float] = []
        real_acquire = turn.acquire

        class Turn:
            def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
                attempts.append(timeout)
                clock.now += timeout
                if len(attempts) == 3:
                    turn.release()  # the reset ends
                return real_acquire(blocking=False)

            def release(self) -> None:
                turn.release()

        result = run(engine, config(), clock, turn=Turn())
        assert attempts == [retention.TURN_SLICE_SECONDS] * 3
        assert result.outcome is Outcome.COMPLETED and result.deleted == 1
        assert not turn.locked()

    def test_budget_reached_while_waiting_for_the_turn(self, engine: Engine) -> None:
        add_services(engine)
        clock = Clock()

        class Busy:
            def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
                clock.now += timeout
                return False

            def release(self) -> None:
                raise AssertionError("never acquired")

        result = run(engine, config(interval_seconds=2.0), clock, turn=Busy())
        assert result.outcome is Outcome.STOPPED_EARLY

    def test_the_turn_is_released_after_a_failing_batch(self, engine: Engine) -> None:
        add_services(engine)
        turn = threading.Lock()

        def broken(*args: Any) -> int:
            raise RuntimeError("boom")

        with pytest.MonkeyPatch.context() as mp:
            mp.setattr(retention, "delete_batch", broken)
            result = run(engine, config(), Clock(), turn=turn)
        assert result.outcome is Outcome.FAILED and not turn.locked()


def test_start_line_comes_before_the_first_delete(
    engine: Engine, caplog: pytest.LogCaptureFixture
) -> None:
    add_services(engine)
    seen: list[list[str]] = []

    def spy(*args: Any) -> int:
        seen.append([r.getMessage() for r in caplog.records])
        return 0

    with pytest.MonkeyPatch.context() as mp, caplog.at_level(logging.INFO):
        mp.setattr(retention, "delete_batch", spy)
        run(engine, config(), Clock())
    assert seen and seen[0][-1].startswith("Metrics cleanup started:")


def test_sqlite_has_no_claim(engine: Engine) -> None:
    calls: list[str] = []
    with pytest.MonkeyPatch.context() as mp:

        def claim(*args: Any) -> bool:
            calls.append("claim")
            return False

        mp.setattr(retention, "try_claim", claim)
        result = run(engine, config(), Clock())
    assert result is not None and calls == []


class TestReviewFixes:
    """Findings from /sdd-validate 005 (2026-12-01)."""

    def test_a_failure_after_committed_batches_reports_them(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        ids = add_services(engine)
        add_checks(engine, ids["active"], [CUT - timedelta(minutes=m + 1) for m in range(500)])
        calls: list[int] = []
        real = retention.delete_batch

        def third_fails(*args: Any) -> int:
            calls.append(1)
            if len(calls) == 3:
                raise OperationalError("DELETE", {}, Exception("canceling statement"))
            return real(*args)

        with pytest.MonkeyPatch.context() as mp, caplog.at_level(logging.INFO):
            mp.setattr(retention, "delete_batch", third_fails)
            result = run(engine, config(batch_size=100), Clock())
        assert result.outcome is Outcome.FAILED and result.deleted == 200
        assert messages(caplog)[-1][1].startswith("Metrics cleanup failed: deleted=200 ")
        assert count(engine) == 300  # the committed batches stay deleted (RF-5)

    def test_a_failing_clock_still_logs_an_end_line_with_the_type_only(
        self, engine: Engine, caplog: pytest.LogCaptureFixture
    ) -> None:
        def broken_clock() -> datetime:
            raise RuntimeError(SECRET)

        with caplog.at_level(logging.INFO):
            result = run(engine, config(), Clock(), clock=broken_clock)
        assert result.outcome is Outcome.FAILED and result.error_type == "RuntimeError"
        [(level, line)] = messages(caplog)
        assert level == logging.WARNING and line.endswith("error=RuntimeError")
        assert all("hunter2" not in r.getMessage() for r in caplog.records)
