"""Spec 003c RNF-5: the reset on PostgreSQL (atomicity, timeouts, RF-10, time zones)."""

import logging
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any
from unittest.mock import patch

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from app.core.demo_settings import DemoConfig
from app.db.models.demo_state import DemoState
from app.db.models.metrics import Metric
from app.db.models.services import Service
from app.services import demo_reset
from app.services.demo_reset import (
    ResetFailed,
    failure_reason,
    load_last_completed_slot,
    run_reset_transaction,
)
from app.services.demo_rules import SeedDefinition
from app.services.monitor import check_service_by_id
from tests.postgres.conftest import AlembicRunner

pytestmark = pytest.mark.postgres

SLOT = datetime(2026, 11, 29, tzinfo=UTC)
DEMO = DemoConfig(
    seeds=(SeedDefinition("Seed", "https://seed.example/", 200, 60),),
    global_cap=20,
    per_host_cap=3,
    min_interval=300,
)
UP = {"status": "UP", "status_code": 200, "response_time_ms": 5.0, "error_message": None}


@pytest.fixture
def url(make_database: Callable[[], str], alembic: AlembicRunner) -> str:
    database = make_database()
    result = alembic(database, "upgrade", "head")
    assert result.returncode == 0, result.output
    return database


@pytest.fixture
def factory(url: str) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(url)
    yield sessionmaker(bind=engine)
    engine.dispose()


def _service(factory: sessionmaker[Session], url: str, origin: str, checks: int = 2) -> int:
    with factory() as db:
        service = Service(name=url, url=url, origin=origin, check_interval=300)
        db.add(service)
        db.flush()
        for _ in range(checks):
            db.add(
                Metric(service_id=service.id, status="UP", status_code=200, response_time_ms=1.0)
            )
        db.commit()
        return service.id


def _snapshot(factory: sessionmaker[Session]) -> tuple[Any, ...]:
    with factory() as db:
        services = sorted((s.id, s.origin, s.is_active) for s in db.query(Service))
        metrics = db.query(Metric).count()
        state = db.query(DemoState).count()
        return services, metrics, state


def _reset(factory: sessionmaker[Session], max_seconds: int = 30, **kwargs: Any) -> Any:
    with factory() as db:
        return run_reset_transaction(
            db, DEMO, SLOT, max_seconds=max_seconds, lock_check=lambda: True, **kwargs
        )


def test_reset_commits_data_and_slot_together(factory: sessionmaker[Session]) -> None:
    visitor = _service(factory, "https://v.example/", "visitor")
    ordinary = _service(factory, "https://o.example/", "ordinary")
    result = _reset(factory)
    assert (result.visitor_services, result.checks) == (1, 2)
    with factory() as db:
        assert db.get(Service, visitor) is None and db.get(Service, ordinary) is not None
        assert db.query(Metric).filter(Metric.service_id == ordinary).count() == 2
    assert load_last_completed_slot(factory) == SLOT


def test_reset_is_atomic_with_the_slot(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _service(factory, "https://v.example/", "visitor")

    def fail_after_the_deletes(db: Session, config: DemoConfig) -> Any:
        raise RuntimeError("failure after the deletes")

    monkeypatch.setattr(demo_reset, "apply_seed_plan", fail_after_the_deletes)
    before = _snapshot(factory)
    with pytest.raises(RuntimeError):
        _reset(factory)
    assert _snapshot(factory) == before and load_last_completed_slot(factory) is None


def test_statement_timeout_rolls_back(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _service(factory, "https://v.example/", "visitor")

    def slow_statement(db: Session, config: DemoConfig) -> Any:
        db.execute(text("SELECT pg_sleep(2)"))  # over the 1 s statement timeout

    monkeypatch.setattr(demo_reset, "apply_seed_plan", slow_statement)
    before = _snapshot(factory)
    started = time.monotonic()
    with pytest.raises(Exception) as exc:
        _reset(factory, max_seconds=1)
    assert time.monotonic() - started < 1.8
    assert failure_reason(exc.value) == "statement timeout"
    assert _snapshot(factory) == before


def test_idle_in_transaction_stall_rolls_back(
    factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
) -> None:
    _service(factory, "https://v.example/", "visitor")

    def stall_then_continue(db: Session, config: DemoConfig) -> Any:
        time.sleep(2)  # the process stalls between statements, past the 1 s idle limit
        db.execute(text("SELECT 1"))

    monkeypatch.setattr(demo_reset, "apply_seed_plan", stall_then_continue)
    before = _snapshot(factory)
    with pytest.raises(Exception) as exc:
        _reset(factory, max_seconds=1)
    assert failure_reason(exc.value) == "stalled in transaction"
    assert _snapshot(factory) == before


def test_elapsed_time_check_between_statements(factory: sessionmaker[Session]) -> None:
    _service(factory, "https://v.example/", "visitor")
    ticks = iter([0.0, 0.1, 0.2, 0.3, 5.0, 5.1, 5.2, 5.3])
    before = _snapshot(factory)
    with pytest.raises(ResetFailed, match="^exceeded 1 s$"):
        _reset(factory, max_seconds=1, monotonic=lambda: next(ticks))
    assert _snapshot(factory) == before


def test_check_in_flight_during_a_reset_stores_nothing(
    factory: sessionmaker[Session], caplog: pytest.LogCaptureFixture
) -> None:
    visitor = _service(factory, "https://v.example/", "visitor", checks=0)
    deletes_done = threading.Event()
    commit_now = threading.Event()

    def hold_before_commit() -> bool:
        deletes_done.set()  # the reset has deleted the service, not yet committed
        assert commit_now.wait(10)
        return True

    def reset() -> None:
        with factory() as db:
            run_reset_transaction(db, DEMO, SLOT, max_seconds=30, lock_check=hold_before_commit)

    resetter = threading.Thread(target=reset)
    resetter.start()
    assert deletes_done.wait(10)

    def check() -> None:
        with (
            patch("app.services.monitor.SessionLocal", factory),
            patch("app.services.monitor.check_service", return_value=UP),
        ):
            check_service_by_id(visitor)  # sees the row, then its insert waits for the reset

    caplog.set_level(logging.INFO)
    checker = threading.Thread(target=check)
    checker.start()
    time.sleep(0.5)
    assert checker.is_alive()  # blocked behind the reset's transaction
    commit_now.set()
    resetter.join(10)
    checker.join(10)
    with factory() as db:
        assert db.query(Metric).filter(Metric.service_id == visitor).count() == 0
    assert f"Service {visitor} no longer exists; check result not stored" in caplog.messages
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


def test_slot_is_stored_time_zone_aware(url: str) -> None:
    engine = create_engine(url, connect_args={"options": "-c timezone=America/Mexico_City"})
    try:
        factory = sessionmaker(bind=engine)
        _reset(factory)
        loaded = load_last_completed_slot(factory)
        assert loaded == SLOT and loaded is not None and loaded.tzinfo == UTC
        with factory() as db:
            raw = db.execute(text("SELECT last_completed_slot FROM demo_state")).scalar_one()
        assert raw.utcoffset() is not None and raw.utcoffset().total_seconds() == -6 * 3600
    finally:
        engine.dispose()
