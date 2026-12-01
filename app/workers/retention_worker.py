"""The metrics-cleanup worker: a daemon thread of its own (spec 005 RF-3, RF-4, RF-7, RF-12).

It runs once when started, then again one cleanup interval after each run ends (fixed
delay). It doesn't use the check scheduler's or the demo scheduler's workers. A stop never
waits for it, and as a daemon thread it never keeps the process alive.

A stop lasts for the rest of the process, so a worker started after a demo-lock loss never
runs. That assumes one application lifespan per process, which holds for `python -m
app.serve` and for every uvicorn worker or reload (each is a new process). Tests that start
several workers call `reset_for_tests()`.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime

from app.core import runtime
from app.core.config import settings
from app.db.session import engine
from app.services.retention import config_from_settings, run_cleanup

logger = logging.getLogger(__name__)

WAIT_SLICE_SECONDS = 1.0  # a long wait re-checks the stop signal at least this often

Stopped = Callable[[], bool]
Wait = Callable[[float], bool]
RunOnce = Callable[[Stopped, Wait], object]


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _default_run(stopped: Stopped, wait: Wait) -> object:
    return run_cleanup(
        engine,
        config_from_settings(settings),
        clock=_utc_now,
        monotonic=time.monotonic,
        stopped=stopped,
        wait=wait,
    )


class Worker:
    def __init__(self, run_once: RunOnce, interval: float, wait: Wait | None) -> None:
        self.stop = threading.Event()
        self._run_once = run_once
        self._interval = interval
        self._interval_wait = wait or self.wait
        self.thread = threading.Thread(target=self._loop, name="metrics-cleanup", daemon=True)

    def stopped(self) -> bool:
        return self.stop.is_set() or _halted.is_set() or runtime.stopping.is_set()

    def wait(self, seconds: float) -> bool:
        """Wait up to `seconds`; True as soon as a stop source is set."""
        deadline = time.monotonic() + seconds
        while not self.stopped():
            left = deadline - time.monotonic()
            if left <= 0:
                return False
            self.stop.wait(min(left, WAIT_SLICE_SECONDS))
        return True

    def _loop(self) -> None:
        while not self.stopped():
            try:
                self._run_once(self.stopped, self.wait)
            except Exception:  # RF-11: never ends the loop
                logger.exception("Metrics cleanup crashed")
            if self._interval_wait(self._interval):
                break


_worker: Worker | None = None
_lock = threading.Lock()
# Set by stop_cleanup_worker() for the rest of the process, so a worker started after a stop
# (the demo lock lost before the lifespan started it) never runs a batch (RF-12).
_halted = threading.Event()


def current() -> Worker | None:
    return _worker


def start_cleanup_worker(
    *, run_once: RunOnce | None = None, interval: float | None = None, wait: Wait | None = None
) -> None:
    """Start the worker; returns at once, the first run happens on the thread (RF-3)."""
    global _worker
    seconds = interval if interval is not None else settings.METRICS_CLEANUP_INTERVAL_MINUTES * 60.0
    with _lock:
        if _worker is not None:
            _worker.stop.set()  # never two workers in one process
        _worker = Worker(run_once or _default_run, seconds, wait)
        _worker.thread.start()


def stop_cleanup_worker() -> None:
    """Start no further batch or run, now or later in this process (RF-12); never waits."""
    with _lock:
        _halted.set()
        if _worker is not None:
            _worker.stop.set()


def reset_for_tests() -> None:
    """Forget a previous stop; only tests start several workers in one process."""
    global _worker
    with _lock:
        _halted.clear()
        _worker = None
