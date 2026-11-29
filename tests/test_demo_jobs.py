"""The demo jobs: their own scheduler (spec 003c RF-6), with real schedulers (RNF-6)."""

import threading
import time
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from app.core.demo_settings import ResetConfig
from app.workers import demo_jobs
from app.workers import scheduler as scheduler_module

NOW = datetime(2026, 11, 28, 15, 0, tzinfo=UTC)


class FakeCoordinator:
    def __init__(self, poll_seconds: int = 60, retry_at: datetime | None = None) -> None:
        self.config = ResetConfig(24, 0, poll_seconds, 10, 30, 5, 10)
        self.retry_at = retry_at
        self.calls: list[str] = []
        self.ran = threading.Event()

    def schedule_retry(self, at: datetime) -> None:
        raise AssertionError("replaced by start_demo_jobs")

    def check_due(self, trigger: str, reconcile: bool = True) -> Any:
        self.calls.append(trigger)
        self.ran.set()


@pytest.fixture(autouse=True)
def stop_after() -> Iterator[None]:
    yield
    demo_jobs.stop_demo_jobs()


def test_job_configuration() -> None:
    coordinator = FakeCoordinator()
    # The real clock: APScheduler computes next_run_time against it, so a fixed date goes stale.
    now = datetime.now(UTC)
    scheduler = demo_jobs.start_demo_jobs(coordinator, now=now)  # type: ignore[arg-type]
    assert scheduler is not scheduler_module.scheduler  # separate from the check jobs
    slot = scheduler.get_job(demo_jobs.SLOT_JOB)
    poll = scheduler.get_job(demo_jobs.POLL_JOB)
    assert slot is not None and poll is not None
    next_midnight = datetime.combine(now.date() + timedelta(days=1), datetime.min.time(), UTC)
    assert slot.next_run_time == next_midnight  # the next slot (anchor 0, every 24 h)
    assert slot.trigger.interval == timedelta(hours=24)
    assert poll.trigger.interval == timedelta(seconds=60)
    for job in (slot, poll):
        assert job.misfire_grace_time == 60  # a run up to one poll interval late still runs
        assert job.coalesce is True and job.max_instances == 1
    assert scheduler.get_job(demo_jobs.RETRY_JOB) is None


def test_pending_retry_is_scheduled_and_replaced() -> None:
    now = datetime.now(UTC).replace(microsecond=0)  # a real scheduler drops past date jobs
    retry = now + timedelta(minutes=10)
    coordinator = FakeCoordinator(retry_at=retry)
    scheduler = demo_jobs.start_demo_jobs(coordinator, now=now)  # type: ignore[arg-type]
    job = scheduler.get_job(demo_jobs.RETRY_JOB)
    assert job is not None and job.next_run_time == retry and job.args == ("retry",)
    later = now + timedelta(minutes=20)
    coordinator.schedule_retry(later)  # what the coordinator calls after a failure
    retried = scheduler.get_job(demo_jobs.RETRY_JOB)
    assert retried is not None and retried.next_run_time == later


def test_demo_job_runs_while_check_workers_are_busy(monkeypatch: pytest.MonkeyPatch) -> None:
    checks = BackgroundScheduler()  # default: 10 workers
    monkeypatch.setattr(scheduler_module, "scheduler", checks)
    release = threading.Event()
    busy = threading.Semaphore(0)

    def slow_check() -> None:
        busy.release()
        release.wait(10)

    for i in range(10):
        checks.add_job(slow_check, "date", run_date=datetime.now(UTC), id=f"check_{i}")
    checks.start()
    try:
        for _ in range(10):
            assert busy.acquire(timeout=5)  # every check worker is now occupied
        coordinator = FakeCoordinator(poll_seconds=1)
        demo_jobs.start_demo_jobs(coordinator, now=datetime.now(UTC))  # type: ignore[arg-type]
        started = time.monotonic()
        assert coordinator.ran.wait(3), "the poll job did not run"
        assert time.monotonic() - started < 2.5 and coordinator.calls[0] == "poll"
    finally:
        release.set()
        checks.shutdown(wait=False)


def test_stop_demo_jobs_is_safe_when_not_started() -> None:
    demo_jobs.stop_demo_jobs()
    demo_jobs.stop_demo_jobs()


def test_sweep_job_runs_every_general_window(caplog: pytest.LogCaptureFixture) -> None:
    demo_jobs.start_demo_jobs(FakeCoordinator(), now=NOW)  # type: ignore[arg-type]
    calls: list[int] = []
    demo_jobs.add_sweep_job(lambda: calls.append(1), 60)
    assert demo_jobs.demo_scheduler is not None
    job = demo_jobs.demo_scheduler.get_job(demo_jobs.SWEEP_JOB)
    assert job is not None and job.trigger.interval == timedelta(seconds=60)
    job.func()
    assert calls == [1]


def test_a_failing_sweep_is_logged_and_never_raises(caplog: pytest.LogCaptureFixture) -> None:
    demo_jobs.start_demo_jobs(FakeCoordinator(), now=NOW)  # type: ignore[arg-type]

    def broken() -> None:
        raise RuntimeError("boom")

    demo_jobs.add_sweep_job(broken, 60)
    assert demo_jobs.demo_scheduler is not None
    job = demo_jobs.demo_scheduler.get_job(demo_jobs.SWEEP_JOB)
    assert job is not None
    job.func()  # must not raise
    assert "Rate limiter sweep failed" in [r.getMessage() for r in caplog.records]


def test_add_sweep_job_without_demo_jobs_is_a_no_op() -> None:
    demo_jobs.add_sweep_job(lambda: None, 60)
