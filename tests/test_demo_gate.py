"""The write gate during a reset, and the stop flag (spec 003c RF-7, RF-13).

The waiter is injected, so no test actually waits for the write wait (RNF-4).
"""

import asyncio
import signal
import threading
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from app.core import runtime
from app.services import demo_gate
from app.services.demo_gate import DemoWriteGateMiddleware, WriteGate

BODY_503 = {"detail": "Demo reset in progress. Retry in a few seconds."}


@pytest.fixture(autouse=True)
def not_stopping() -> Iterator[None]:
    runtime.stopping.clear()
    yield
    runtime.stopping.clear()


def _gate(waiter: Any = None, max_waiting: int = 10) -> WriteGate:
    if waiter is None:
        return WriteGate(write_wait=5, max_waiting=max_waiting)
    return WriteGate(write_wait=5, max_waiting=max_waiting, waiter=waiter)


# ---------------------------------------------------------------------------
# The gate core
# ---------------------------------------------------------------------------


class TestWriteGate:
    def test_open_gate_admits_and_counts_in_progress(self) -> None:
        gate = _gate()
        assert asyncio.run(gate.admit()) is True
        assert gate.in_progress == 1
        gate.release()
        assert gate.in_progress == 0

    def test_closed_gate_holds_until_opened(self) -> None:
        gate = _gate()
        calls: list[float] = []

        async def waiter(event: asyncio.Event, timeout: float) -> bool:
            calls.append(timeout)
            gate.open()  # the reset ends while the write waits
            await event.wait()
            return True

        gate = _gate(waiter)
        gate.close()
        assert asyncio.run(gate.admit()) is True
        assert len(calls) == 1 and 0 < calls[0] <= 5
        assert gate.in_progress == 1 and gate.waiting == 0

    def test_wait_ending_with_the_gate_closed_rejects(self) -> None:
        async def waiter(event: asyncio.Event, timeout: float) -> bool:
            return False  # the write wait ended

        gate = _gate(waiter)
        gate.close()
        assert asyncio.run(gate.admit()) is False
        assert gate.in_progress == 0 and gate.waiting == 0

    def test_waiting_limit_rejects_at_once(self) -> None:
        release = asyncio.Event()
        calls: list[int] = []

        async def waiter(event: asyncio.Event, timeout: float) -> bool:
            calls.append(1)
            await release.wait()
            return False

        gate = _gate(waiter, max_waiting=1)
        gate.close()

        async def scenario() -> tuple[bool, bool]:
            first = asyncio.create_task(gate.admit())
            await asyncio.sleep(0)  # the first write is now waiting
            second = await gate.admit()  # limit reached: rejected without waiting
            release.set()
            return await first, second

        assert asyncio.run(scenario()) == (False, False)
        assert calls == [1]

    def test_stop_during_the_wait_rejects_even_if_the_gate_opens(self) -> None:
        async def waiter(event: asyncio.Event, timeout: float) -> bool:
            runtime.stopping.set()
            gate.open()
            return True

        gate = _gate(waiter)
        gate.close()
        assert asyncio.run(gate.admit()) is False
        assert gate.in_progress == 0

    def test_stopping_rejects_a_new_write_while_closed(self) -> None:
        async def waiter(event: asyncio.Event, timeout: float) -> bool:
            raise AssertionError("must not wait")

        gate = _gate(waiter)
        gate.close()
        runtime.stopping.set()
        assert asyncio.run(gate.admit()) is False

    def test_stopping_does_not_affect_writes_while_open(self) -> None:
        runtime.stopping.set()
        assert asyncio.run(_gate().admit()) is True

    def test_drain_when_idle_returns_at_once(self) -> None:
        assert _gate().drain(0) is True

    def test_drain_with_a_write_in_progress_times_out(self) -> None:
        gate = _gate()
        asyncio.run(gate.admit())
        assert gate.drain(0) is False

    def test_drain_returns_when_the_write_finishes(self) -> None:
        gate = _gate()
        asyncio.run(gate.admit())
        finished = threading.Timer(0.05, gate.release)
        finished.start()
        assert gate.drain(5) is True
        finished.join()

    def test_default_waiter_returns_when_the_event_is_set(self) -> None:
        async def scenario() -> tuple[bool, bool]:
            event = asyncio.Event()
            event.set()
            opened = await demo_gate.wait_for_event(event, 1)
            return opened, await demo_gate.wait_for_event(asyncio.Event(), 0.01)

        assert asyncio.run(scenario()) == (True, False)


# ---------------------------------------------------------------------------
# The middleware
# ---------------------------------------------------------------------------


class Limited:
    """A stand-in for 003b's rate check: outside the gate, answers 429 on /limited."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] == "/limited":
            await JSONResponse({"detail": "Too many requests"}, status_code=429)(
                scope, receive, send
            )
            return
        await self.app(scope, receive, send)


def _app(processed: list[str]) -> FastAPI:
    app = FastAPI()

    @app.get("/items")
    def read() -> dict[str, str]:
        processed.append("GET")
        return {"ok": "read"}

    @app.post("/items")
    def write() -> dict[str, str]:
        processed.append("POST")
        return {"ok": "write"}

    @app.post("/limited")
    def limited() -> dict[str, str]:
        processed.append("limited")
        return {}

    app.add_middleware(DemoWriteGateMiddleware)
    app.add_middleware(Limited)  # added last = outermost, as 003b will be
    return app


Waiter = Callable[[asyncio.Event, float], Awaitable[bool]]


async def _times_out(event: asyncio.Event, timeout: float) -> bool:
    return False


class TestMiddleware:
    @pytest.fixture
    def install(self, monkeypatch: pytest.MonkeyPatch) -> Callable[..., WriteGate]:
        def install_gate(waiter: Waiter = _times_out, max_waiting: int = 10) -> WriteGate:
            gate = WriteGate(write_wait=7, max_waiting=max_waiting, waiter=waiter)
            monkeypatch.setattr(demo_gate, "gate", gate)
            return gate

        return install_gate

    def test_no_gate_passes_everything_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(demo_gate, "gate", None)
        processed: list[str] = []
        with TestClient(_app(processed)) as client:
            assert client.post("/items").status_code == 200
        assert processed == ["POST"]

    def test_open_gate_processes_writes(self, install: Callable[..., WriteGate]) -> None:
        gate = install()
        processed: list[str] = []
        with TestClient(_app(processed)) as client:
            assert client.post("/items").json() == {"ok": "write"}
        assert processed == ["POST"] and gate.in_progress == 0

    def test_closed_gate_serves_reads(self, install: Callable[..., WriteGate]) -> None:
        install().close()
        processed: list[str] = []
        with TestClient(_app(processed)) as client:
            assert client.get("/items").status_code == 200
        assert processed == ["GET"]

    def test_write_after_the_wait_gets_503(self, install: Callable[..., WriteGate]) -> None:
        install().close()
        processed: list[str] = []
        with TestClient(_app(processed)) as client:
            response = client.post("/items")
        assert response.status_code == 503
        assert response.json() == BODY_503
        assert response.headers["Retry-After"] == "7"
        assert processed == []

    def test_write_proceeds_when_the_gate_opens(self, install: Callable[..., WriteGate]) -> None:
        holder: dict[str, WriteGate] = {}

        async def opens(event: asyncio.Event, timeout: float) -> bool:
            holder["gate"].open()
            await event.wait()
            return True

        holder["gate"] = gate = install(opens)
        gate.close()
        processed: list[str] = []
        with TestClient(_app(processed)) as client:
            assert client.post("/items").status_code == 200
        assert processed == ["POST"]

    def test_a_429_is_never_held(self, install: Callable[..., WriteGate]) -> None:
        async def must_not_wait(event: asyncio.Event, timeout: float) -> bool:
            raise AssertionError("a rate-limited write must not wait")

        install(must_not_wait).close()
        processed: list[str] = []
        with TestClient(_app(processed)) as client:
            assert client.post("/limited").status_code == 429
        assert processed == []

    def test_the_app_installs_the_gate_without_changing_the_schema(self) -> None:
        from app.main import app

        classes: list[object] = [m.cls for m in app.user_middleware]
        assert DemoWriteGateMiddleware in classes


# ---------------------------------------------------------------------------
# RF-13: the stop flag
# ---------------------------------------------------------------------------


def test_wrap_stop_signals_sets_stopping_and_calls_the_previous_handler() -> None:
    called: list[int] = []
    previous_term = signal.signal(signal.SIGTERM, lambda signum, frame: called.append(signum))
    previous_int = signal.getsignal(signal.SIGINT)
    try:
        runtime.wrap_stop_signals()
        signal.raise_signal(signal.SIGTERM)
        assert runtime.stopping.is_set() and called == [signal.SIGTERM]
    finally:
        signal.signal(signal.SIGTERM, previous_term)
        signal.signal(signal.SIGINT, previous_int)
