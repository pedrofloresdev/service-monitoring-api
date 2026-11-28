"""The write gate used by the demo reset (spec 003c RF-7, RF-13; plan §7.7).

While a reset runs, the gate is closed: non-write requests are served normally, and a write
waits (on the event loop, without a request worker) for the gate to open, up to the write
wait, with at most `max_waiting` writes waiting. Otherwise it gets a 503 and is not
processed. The reset thread drains the writes already in progress before it starts.

The core is thread-safe: the reset closes, opens and drains the gate from its own thread;
the middleware admits and releases writes on the event loop. The loop's `asyncio.Event` is
only touched through `call_soon_threadsafe`, and waiters re-check the state under the lock.
"""

from __future__ import annotations

import asyncio
import threading
import time
from collections.abc import Awaitable, Callable

from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core import runtime
from app.services.demo_reset_rules import is_write

RESET_IN_PROGRESS = "Demo reset in progress. Retry in a few seconds."

Waiter = Callable[[asyncio.Event, float], Awaitable[bool]]


async def wait_for_event(event: asyncio.Event, timeout: float) -> bool:
    """True when the event is set within the timeout."""
    try:
        await asyncio.wait_for(event.wait(), timeout)
    except TimeoutError:
        return False
    return True


class WriteGate:
    def __init__(self, write_wait: int, max_waiting: int, waiter: Waiter = wait_for_event) -> None:
        self.write_wait = write_wait
        self._max_waiting = max_waiting
        self._waiter = waiter
        self._lock = threading.Lock()
        self._idle = threading.Condition(self._lock)
        self._closed = False
        self._in_progress = 0
        self._waiting = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._opened: asyncio.Event | None = None

    @property
    def in_progress(self) -> int:
        return self._in_progress

    @property
    def waiting(self) -> int:
        return self._waiting

    def _notify(self) -> None:
        """Mirror the state into the loop's event (call with the lock held)."""
        if self._loop is None or self._opened is None or self._loop.is_closed():
            return
        action = self._opened.clear if self._closed else self._opened.set
        self._loop.call_soon_threadsafe(action)

    def _event(self) -> asyncio.Event:
        """The opened-event of the running loop (call with the lock held)."""
        loop = asyncio.get_running_loop()
        if self._opened is None or self._loop is not loop:
            self._loop = loop
            self._opened = asyncio.Event()
            if not self._closed:
                self._opened.set()
        return self._opened

    # -- used by the reset (any thread) ---------------------------------------------------

    def close(self) -> None:
        with self._lock:
            self._closed = True
            self._notify()

    def open(self) -> None:
        with self._lock:
            self._closed = False
            self._notify()

    def drain(self, timeout: float) -> bool:
        """Wait until no write is in progress; False if some still are after the timeout."""
        with self._idle:
            return self._idle.wait_for(lambda: self._in_progress == 0, timeout)

    # -- used by the middleware (event loop) ----------------------------------------------

    async def admit(self) -> bool:
        with self._lock:
            if not self._closed:
                self._in_progress += 1
                return True
            if runtime.stopping.is_set() or self._waiting >= self._max_waiting:
                return False
            self._waiting += 1
            event = self._event()
        try:
            deadline = time.monotonic() + self.write_wait
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                woke = await self._waiter(event, remaining)
                with self._lock:
                    if runtime.stopping.is_set():  # RF-13: waiting writes are not processed
                        return False
                    if not self._closed:
                        self._in_progress += 1
                        return True
                if not woke:
                    return False
        finally:
            with self._lock:
                self._waiting -= 1

    def release(self) -> None:
        with self._idle:
            self._in_progress -= 1
            self._idle.notify_all()


# Set at startup while demo mode is on; None means every request passes through.
gate: WriteGate | None = None


class DemoWriteGateMiddleware:
    """Pure ASGI, so a waiting write occupies no request worker (spec S1).

    Spec 003b adds its rate-limit middleware outside this one, so a 429 is never held.
    """

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        current = gate
        if current is None or scope["type"] != "http" or not is_write(scope["method"]):
            await self.app(scope, receive, send)
            return
        if not await current.admit():
            response = JSONResponse(
                {"detail": RESET_IN_PROGRESS},
                status_code=503,
                headers={"Retry-After": str(current.write_wait)},
            )
            await response(scope, receive, send)
            return
        try:
            await self.app(scope, receive, send)  # in progress until the response is produced
        finally:
            current.release()
