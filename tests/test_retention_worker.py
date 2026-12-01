"""The metrics-cleanup worker (spec 005 RF-3, RF-4, RF-7, RF-11, RF-12; plan §5)."""

import logging
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from apscheduler.schedulers.background import BackgroundScheduler

from app.core import runtime
from app.workers import retention_worker
from app.workers.retention_worker import start_cleanup_worker, stop_cleanup_worker

Stopped = Callable[[], bool]
Wait = Callable[[float], bool]


@pytest.fixture(autouse=True)
def clean() -> Iterator[None]:
    runtime.stopping.clear()
    retention_worker.reset_for_tests()
    yield
    stop_cleanup_worker()
    runtime.stopping.clear()
    retention_worker.reset_for_tests()


def join() -> None:
    worker = retention_worker.current()
    assert worker is not None
    worker.thread.join(5)
    assert not worker.thread.is_alive()


class Script:
    """A fake wait: records each delay and stops the loop after `runs` runs."""

    def __init__(self, runs: int) -> None:
        self.runs = runs
        self.events: list[str] = []

    def run_once(self, stopped: Stopped, wait: Wait) -> None:
        self.events.append("run")

    def wait(self, seconds: float) -> bool:
        self.events.append(f"wait {seconds:g}")
        return self.events.count("run") >= self.runs


def test_start_returns_at_once_and_runs_on_a_daemon_thread() -> None:
    entered = threading.Event()
    release = threading.Event()
    seen: dict[str, Any] = {}

    def run_once(stopped: Stopped, wait: Wait) -> None:
        seen["thread"] = threading.current_thread()
        entered.set()
        release.wait(5)

    started = time.monotonic()
    start_cleanup_worker(run_once=run_once, interval=3600)
    assert time.monotonic() - started < 0.5  # serving never waits for the first run
    assert entered.wait(5)
    assert seen["thread"].name == "metrics-cleanup" and seen["thread"].daemon
    release.set()
    stop_cleanup_worker()
    join()


def test_fixed_delay_after_each_run() -> None:
    script = Script(runs=3)
    start_cleanup_worker(run_once=script.run_once, interval=600, wait=script.wait)
    join()
    assert script.events == ["run", "wait 600", "run", "wait 600", "run", "wait 600"]


def test_an_exception_in_a_run_does_not_end_the_loop(caplog: pytest.LogCaptureFixture) -> None:
    script = Script(runs=2)

    def failing(stopped: Stopped, wait: Wait) -> None:
        script.events.append("run")
        raise RuntimeError("boom")

    with caplog.at_level(logging.ERROR):
        start_cleanup_worker(run_once=failing, interval=60, wait=script.wait)
        join()
    assert script.events.count("run") == 2
    assert any("Metrics cleanup crashed" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize("source", ["stop_cleanup_worker", "runtime.stopping"])
def test_each_stop_source_ends_the_loop_and_is_seen_by_the_run(source: str) -> None:
    inside = threading.Event()
    seen: list[bool] = []

    def run_once(stopped: Stopped, wait: Wait) -> None:
        inside.set()
        while not stopped():
            time.sleep(0.01)
        seen.append(wait(0.1))  # a pause after a stop reports the stop

    start_cleanup_worker(run_once=run_once, interval=3600)
    assert inside.wait(5)
    worker = retention_worker.current()
    if source == "runtime.stopping":
        runtime.stopping.set()
    else:
        stop_cleanup_worker()
    assert worker is not None
    worker.thread.join(5)
    assert not worker.thread.is_alive() and seen == [True]


def test_stop_never_waits_for_a_blocked_run() -> None:
    release = threading.Event()
    start_cleanup_worker(run_once=lambda s, w: release.wait(5), interval=3600)
    started = time.monotonic()
    stop_cleanup_worker()
    assert time.monotonic() - started < 0.2
    release.set()


def test_the_interval_wait_wakes_on_a_stop_signal() -> None:
    ran = threading.Event()
    start_cleanup_worker(run_once=lambda s, w: ran.set(), interval=3600)
    assert ran.wait(5)
    runtime.stopping.set()
    join()


def test_stop_without_a_worker_is_harmless() -> None:
    stop_cleanup_worker()
    stop_cleanup_worker()


def test_scheduled_checks_keep_running_while_a_cleanup_is_blocked() -> None:
    release = threading.Event()
    fired: list[float] = []
    scheduler = BackgroundScheduler()
    scheduler.add_job(lambda: fired.append(time.monotonic()), "interval", seconds=0.1)
    start_cleanup_worker(run_once=lambda s, w: release.wait(5), interval=3600)
    scheduler.start()
    try:
        time.sleep(0.65)
    finally:
        scheduler.shutdown(wait=False)
        release.set()
    assert len(fired) >= 5  # every 0.1 s, never held back by the cleanup


def test_default_run_uses_the_engine_and_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[dict[str, Any]] = []
    stop_after: list[bool] = []

    def fake_run_cleanup(engine: Any, config: Any, **kwargs: Any) -> None:
        calls.append({"engine": engine, "config": config, **kwargs})
        stop_after.append(True)

    monkeypatch.setattr(retention_worker, "run_cleanup", fake_run_cleanup)
    start_cleanup_worker(wait=lambda s: bool(stop_after))
    join()
    [call] = calls
    from app.db.session import engine

    assert call["engine"] is engine
    assert call["config"].interval_seconds == 3600.0
    assert {"clock", "monotonic", "stopped", "wait"} <= call.keys()


def test_a_worker_started_after_a_stop_never_runs() -> None:
    """Finding 4: the demo lock was lost before the lifespan started the worker."""
    stop_cleanup_worker()  # the lock-lost callback, with no worker yet
    ran: list[str] = []
    start_cleanup_worker(run_once=lambda s, w: ran.append("run"), interval=3600)
    join()
    assert ran == []


def test_starting_again_stops_the_previous_worker() -> None:
    release = threading.Event()
    start_cleanup_worker(run_once=lambda s, w: release.wait(5), interval=3600)
    first = retention_worker.current()
    start_cleanup_worker(run_once=lambda s, w: None, interval=3600)
    assert first is not None and first.stopped()
    release.set()
