"""Process-wide state set by the project start command (spec 003d RF-2, RF-7a).

This lives in an application module, not in `app/serve.py`: `python -m app.serve` runs that
file as `__main__`, a separate module object, so a flag there would never be seen by the app.
Processes spawned by auto-reload or extra workers start a fresh interpreter, so they don't
have the flag.
"""

from __future__ import annotations

import signal
import threading
from types import FrameType
from typing import Protocol

START_COMMAND_MESSAGE = (
    "Demo mode must be started with the project start command (python -m app.serve)"
)


class LockStatus(Protocol):
    def is_held(self) -> bool: ...


# Spec 003c RF-13: set by a stop signal, so writes waiting for a reset are not processed.
# uvicorn finishes in-flight requests before the application's shutdown runs, too late.
stopping = threading.Event()

_started_by_serve = False
_demo_lock: LockStatus | None = None


def mark_started_by_serve() -> None:
    """Set by the start command in this process, just before the server starts."""
    global _started_by_serve
    _started_by_serve = True


def started_by_serve() -> bool:
    return _started_by_serve


def set_demo_lock(lock: LockStatus) -> None:
    global _demo_lock
    _demo_lock = lock


def demo_lock_is_held() -> bool:
    """A fresh check that this process holds the demo lock (RF-7a); False without a lock."""
    return _demo_lock is not None and _demo_lock.is_held()


def wrap_stop_signals() -> None:
    """Chain a handler that sets `stopping` in front of the server's stop handlers.

    Called from the application's startup, in the main thread, after the server has
    installed its own handlers; the server restores its saved handlers when it exits.
    """
    if threading.current_thread() is not threading.main_thread():
        return
    for signum in (signal.SIGTERM, signal.SIGINT):
        previous = signal.getsignal(signum)

        def handler(number: int, frame: FrameType | None, previous: object = previous) -> None:
            stopping.set()
            if callable(previous):
                previous(number, frame)
            else:  # the default action: restore it and let it happen
                signal.signal(number, signal.SIG_DFL)
                signal.raise_signal(number)

        signal.signal(signum, handler)
