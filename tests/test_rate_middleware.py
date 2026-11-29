"""The rate-limit middleware (spec 003b RF-4, RF-6 to RF-8, RF-12 to RF-14).

Client addresses are injected with `TestClient(client=...)` and time with a fake clock (RNF-4,
RNF-8).
"""

import asyncio
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from app.core.demo_settings import RateConfig
from app.services import demo_gate, rate_limiter, rate_middleware
from app.services.demo_gate import DemoWriteGateMiddleware, WriteGate
from app.services.rate_limiter import RateLimiter
from app.services.rate_middleware import RateLimitMiddleware


def _config(**overrides: int) -> RateConfig:
    values = {
        "general_limit": 2,
        "general_window": 60,
        "write_limit": 1,
        "write_window": 60,
        "per_client_cap": 3,
        "proxy_hops": 0,
        "max_forwarded": 100,
        "ipv6_prefix": 64,
        "max_clients": 100,
        **overrides,
    }
    return RateConfig(**values)


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    fake = Clock()
    monkeypatch.setattr(rate_middleware, "clock", fake)
    monkeypatch.setattr(rate_middleware, "_last_invalid_warning", float("-inf"))
    return fake


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch, clock: Clock) -> Callable[..., RateLimiter]:
    def install_limiter(**overrides: int) -> RateLimiter:
        limiter = RateLimiter(_config(**overrides))
        monkeypatch.setattr(rate_limiter, "limiter", limiter)
        return limiter

    monkeypatch.setattr(demo_gate, "gate", None)
    return install_limiter


def _app(processed: list[str]) -> FastAPI:
    app = FastAPI()

    @app.get("/items")
    def read(request: Request) -> dict[str, Any]:
        processed.append("GET")
        return {"client": getattr(request.state, "demo_client", None)}

    @app.post("/items")
    def write() -> dict[str, str]:
        processed.append("POST")
        return {}

    @app.get("/health")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    app.add_middleware(DemoWriteGateMiddleware)
    app.add_middleware(RateLimitMiddleware)  # outermost, as in app.main
    return app


def _client(app: FastAPI, address: str = "203.0.113.7") -> TestClient:
    return TestClient(app, client=(address, 50000))


# ---------------------------------------------------------------------------
# The 429 (RF-4, RF-6)
# ---------------------------------------------------------------------------


class Test429:
    def test_body_and_retry_after(self, install: Callable[..., RateLimiter], clock: Clock) -> None:
        install()
        processed: list[str] = []
        with _client(_app(processed)) as client:
            assert client.get("/items").status_code == 200
            clock.now += 10
            assert client.get("/items").status_code == 200
            clock.now += 5.5
            response = client.get("/items")
        assert response.status_code == 429
        assert response.headers["content-type"] == "application/json"
        assert response.headers["retry-after"] == "45"  # 1000 + 60 − 1015.5, rounded up
        assert response.json() == {
            "detail": "Rate limit exceeded: general limit (2 requests per 60 s). "
            "Retry after 45 seconds."
        }
        assert processed == ["GET", "GET"]

    def test_head_gets_the_headers_without_a_body(
        self, install: Callable[..., RateLimiter]
    ) -> None:
        install(general_limit=1)
        with _client(_app([])) as client:
            client.get("/items")
            response = client.head("/items")
        assert response.status_code == 429 and response.content == b""
        assert response.headers["retry-after"] == "60"

    def test_write_limit_message(self, install: Callable[..., RateLimiter]) -> None:
        install(general_limit=10)
        with _client(_app([])) as client:
            assert client.post("/items").status_code == 200
            response = client.post("/items")
        assert response.status_code == 429
        assert response.json()["detail"] == (
            "Rate limit exceeded: write limit (1 requests per 60 s). Retry after 60 seconds."
        )

    def test_passes_again_once_the_window_allows(
        self, install: Callable[..., RateLimiter], clock: Clock
    ) -> None:
        install(general_limit=1)
        with _client(_app([])) as client:
            client.get("/items")
            assert client.get("/items").status_code == 429
            clock.now += 60
            assert client.get("/items").status_code == 200


class TestClassification:
    def test_liveness_is_never_counted(self, install: Callable[..., RateLimiter]) -> None:
        install(general_limit=1)
        with _client(_app([])) as client:
            for _ in range(5):
                assert client.get("/health").status_code == 200
                assert client.post("/health").status_code == 405  # still liveness: not a write
            assert client.get("/items").status_code == 200

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/docs"),
            ("GET", "/openapi.json"),
            ("GET", "/nope"),
            ("OPTIONS", "/items"),
            ("GET", "/health/"),
        ],
    )
    def test_other_requests_are_counted(
        self, install: Callable[..., RateLimiter], method: str, path: str
    ) -> None:
        install(general_limit=1)
        with _client(_app([])) as client:
            client.request(method, path)
            assert client.get("/items").status_code == 429


# ---------------------------------------------------------------------------
# RF-7: before the write gate and every other response
# ---------------------------------------------------------------------------


class TestPrecedence:
    def test_a_429_is_answered_at_once_during_a_reset(
        self, install: Callable[..., RateLimiter], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        install(general_limit=1)

        async def must_not_wait(event: asyncio.Event, timeout: float) -> bool:
            raise AssertionError("a rate-limited write must not reach the gate")

        gate = WriteGate(5, 10, waiter=must_not_wait)
        with _client(_app([])) as client:
            client.get("/items")
            monkeypatch.setattr(demo_gate, "gate", gate)
            gate.close()  # a reset is running
            assert client.post("/items").status_code == 429
        assert gate.waiting == 0 and gate.in_progress == 0

    def test_before_404_and_422_of_the_real_app(
        self, install: Callable[..., RateLimiter], client: TestClient
    ) -> None:
        install(general_limit=1, write_limit=10)
        assert client.get("/api/v1/services/9999").status_code == 404
        assert client.get("/api/v1/services/9999").status_code == 429
        assert client.post("/api/v1/services", json={}).status_code == 429  # not 422

    def test_the_app_installs_it_outermost(self) -> None:
        from app.main import app

        classes: list[object] = [m.cls for m in app.user_middleware]
        assert classes.index(RateLimitMiddleware) < classes.index(DemoWriteGateMiddleware)


# ---------------------------------------------------------------------------
# RF-8: client identification
# ---------------------------------------------------------------------------


class TestClients:
    def test_zero_hops_ignores_a_forged_header(self, install: Callable[..., RateLimiter]) -> None:
        install(general_limit=1)
        with _client(_app([])) as client:
            client.get("/items", headers={"X-Forwarded-For": "198.51.100.1"})
            forged = client.get("/items", headers={"X-Forwarded-For": "198.51.100.2"})
        assert forged.status_code == 429

    def test_n_hops_uses_the_nth_entry_from_the_right(
        self, install: Callable[..., RateLimiter]
    ) -> None:
        install(general_limit=1, proxy_hops=2)
        with _client(_app([]), "10.0.0.1") as client:
            first = client.get("/items", headers={"X-Forwarded-For": "198.51.100.1, 10.9.9.9"})
            other = client.get("/items", headers={"X-Forwarded-For": "198.51.100.2, 10.9.9.9"})
            again = client.get("/items", headers={"X-Forwarded-For": "198.51.100.1, 10.8.8.8"})
        assert first.json() == {"client": "198.51.100.1"} and other.status_code == 200
        assert again.status_code == 429

    def test_invalid_entry_falls_back_and_warns_once_a_minute(
        self, install: Callable[..., RateLimiter], clock: Clock, caplog: pytest.LogCaptureFixture
    ) -> None:
        install(general_limit=10, proxy_hops=1)
        with _client(_app([]), "10.0.0.1") as client:
            response = client.get("/items", headers={"X-Forwarded-For": "not-an-ip"})
            client.get("/items", headers={"X-Forwarded-For": "203.0.113.007"})
            clock.now += 60
            client.get("/items", headers={"X-Forwarded-For": "[203.0.113.7]"})
        assert response.json() == {"client": "10.0.0.1"}  # the connection address
        warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert (
            warnings
            == ["Ignored an invalid X-Forwarded-For entry; using the connection address"] * 2
        )
        _assert_no_addresses(caplog)

    @pytest.mark.parametrize(
        ("address", "key"),
        [
            ("::ffff:203.0.113.7", "203.0.113.7"),
            ("2001:db8:aaaa:bbbb:1::5", "2001:db8:aaaa:bbbb::/64"),
            ("fe80::1%eth0", "fe80::/64"),
            ("testclient", "unknown"),
        ],
    )
    def test_connection_address_forms(
        self, install: Callable[..., RateLimiter], address: str, key: str
    ) -> None:
        install()
        with _client(_app([]), address) as client:
            assert client.get("/items").json() == {"client": key}

    def test_one_ipv6_prefix_is_one_client(self, install: Callable[..., RateLimiter]) -> None:
        install(general_limit=1)
        app = _app([])
        with _client(app, "2001:db8:aaaa:bbbb::1") as first:
            first.get("/items")
        with _client(app, "2001:db8:aaaa:bbbb::2") as second:
            assert second.get("/items").status_code == 429


# ---------------------------------------------------------------------------
# RF-12, RF-13, RF-14
# ---------------------------------------------------------------------------


def _assert_no_addresses(caplog: pytest.LogCaptureFixture) -> None:
    text = " ".join(r.getMessage() + str(r.exc_text or "") for r in caplog.records)
    for address in ("203.0.113", "198.51.100", "10.0.0.1", "2001:db8"):
        assert address not in text


class TestFailOpen:
    def test_a_limiter_error_is_logged_and_the_request_processed_uncounted(
        self, install: Callable[..., RateLimiter], caplog: pytest.LogCaptureFixture
    ) -> None:
        limiter = install(general_limit=1)

        def broken(client: str, is_write: bool, now: float) -> Any:
            raise ValueError(f"bad state for {client}")  # an error text with the address

        limiter.check = broken  # type: ignore[method-assign]
        processed: list[str] = []
        with _client(_app(processed), "203.0.113.7") as client:
            first = client.get("/items")
            assert client.get("/items").status_code == 200
        assert first.status_code == 200
        # The client key is still passed on, so the per-client cap (RF-9) keeps applying.
        assert first.json() == {"client": "203.0.113.7"}
        assert processed == ["GET", "GET"]
        errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert (
            errors
            == ["Rate limiter failed (ValueError); request processed without rate limiting"] * 2
        )
        assert all(r.exc_info is None for r in caplog.records if r.levelname == "ERROR")
        _assert_no_addresses(caplog)


class TestDemoModeOff:
    def test_nothing_is_limited(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(rate_limiter, "limiter", None)
        processed: list[str] = []
        with _client(_app(processed)) as client:
            for _ in range(30):
                assert client.post("/items").status_code == 200
        assert len(processed) == 30


@pytest.fixture(autouse=True)
def no_limiter_after(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(rate_limiter, "limiter", rate_limiter.limiter)
    yield
