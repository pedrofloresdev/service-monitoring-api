"""Schedule reconciliation after a reset (spec 003c RF-5), with a real scheduler (RNF-6)."""

import threading
import time
from collections.abc import Iterator
from datetime import timedelta

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.db.base import Base
from app.db.models.services import Service
from app.workers import scheduler as scheduler_module


@pytest.fixture
def factory(monkeypatch: pytest.MonkeyPatch) -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    session_factory = sessionmaker(bind=engine)
    monkeypatch.setattr(scheduler_module, "SessionLocal", session_factory)
    yield session_factory
    engine.dispose()


@pytest.fixture
def real(monkeypatch: pytest.MonkeyPatch) -> Iterator[BackgroundScheduler]:
    scheduler = BackgroundScheduler()
    scheduler.start(paused=True)  # next run times are computed, nothing runs
    monkeypatch.setattr(scheduler_module, "scheduler", scheduler)
    yield scheduler
    scheduler.shutdown(wait=False)


def _add(factory: sessionmaker[Session], interval: int = 60, active: bool = True) -> int:
    with factory() as db:
        service = Service(
            name="s",
            url=f"https://s{time.monotonic_ns()}.example/",
            check_interval=interval,
            is_active=active,
        )
        db.add(service)
        db.commit()
        return service.id


def _intervals(scheduler: BackgroundScheduler) -> dict[str, timedelta]:
    return {
        job.id: job.trigger.interval
        for job in scheduler.get_jobs()
        if job.id.startswith("service_")
    }


def test_missing_job_is_added(factory: sessionmaker[Session], real: BackgroundScheduler) -> None:
    service_id = _add(factory, interval=120)
    scheduler_module.reconcile_schedules()
    assert _intervals(real) == {f"service_{service_id}": timedelta(seconds=120)}


def test_wrong_interval_is_replaced(
    factory: sessionmaker[Session], real: BackgroundScheduler
) -> None:
    service_id = _add(factory, interval=300)
    real.add_job(lambda: None, "interval", seconds=60, id=f"service_{service_id}")
    scheduler_module.reconcile_schedules()
    assert _intervals(real) == {f"service_{service_id}": timedelta(seconds=300)}


def test_jobs_of_deleted_or_inactive_services_are_removed(
    factory: sessionmaker[Session], real: BackgroundScheduler
) -> None:
    inactive = _add(factory, active=False)
    real.add_job(lambda: None, "interval", seconds=60, id=f"service_{inactive}")
    real.add_job(lambda: None, "interval", seconds=60, id="service_999")  # deleted by a reset
    real.add_job(lambda: None, "date", id="first_check_5")  # not a service job: left alone
    scheduler_module.reconcile_schedules()
    assert _intervals(real) == {}
    assert real.get_job("first_check_5") is not None


def test_correct_job_is_untouched(
    factory: sessionmaker[Session], real: BackgroundScheduler
) -> None:
    service_id = _add(factory, interval=60)
    scheduler_module.reconcile_schedules()
    job = real.get_job(f"service_{service_id}")
    assert job is not None
    before = job.next_run_time
    time.sleep(0.05)
    scheduler_module.reconcile_schedules()
    after = real.get_job(f"service_{service_id}")
    assert after is not None and after.next_run_time == before  # the timer did not restart


def test_first_checks_are_scheduled(
    factory: sessionmaker[Session], real: BackgroundScheduler
) -> None:
    service_id = _add(factory)
    scheduler_module.reconcile_schedules(first_check_ids=[service_id])
    job = real.get_job(f"first_check_{service_id}")
    assert job is not None and job.misfire_grace_time is None


def test_request_schedule_change_waits_for_its_turn_and_survives(
    factory: sessionmaker[Session], real: BackgroundScheduler, monkeypatch: pytest.MonkeyPatch
) -> None:
    service_id = _add(factory, interval=60)
    real_read = scheduler_module._active_intervals
    request_done = threading.Event()

    def update_request() -> None:
        with factory() as db:  # a PATCH commits a new interval during reconciliation
            service = db.get(Service, service_id)
            assert service is not None
            service.check_interval = 120
            db.commit()
            db.refresh(service)
            scheduler_module.schedule_service(service)  # must wait for reconciliation
        request_done.set()

    def slow_read() -> dict[int, int]:
        intervals = real_read()  # reconciliation has read 60
        threading.Thread(target=update_request).start()
        assert not request_done.wait(0.2)  # blocked while reconciliation holds its turn
        return intervals

    monkeypatch.setattr(scheduler_module, "_active_intervals", slow_read)
    scheduler_module.reconcile_schedules()
    assert request_done.wait(5)
    assert _intervals(real) == {f"service_{service_id}": timedelta(seconds=120)}
