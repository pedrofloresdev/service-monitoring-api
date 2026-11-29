"""The waiting responder (spec 003d amendment 1, RF-5a)."""

import json
import logging
import socket
from collections.abc import Iterator

import httpx
import pytest

from app.services.waiting_responder import (
    ResponderError,
    WaitingResponder,
    answer,
)

HOST = "127.0.0.1"


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind((HOST, 0))
        port: int = sock.getsockname()[1]
        return port


class TestAnswer:
    @pytest.mark.parametrize("method", ["GET", "HEAD"])
    def test_health_is_200_starting(self, method: str) -> None:
        status, headers, body = answer(method, "/health")
        assert status == 200
        assert headers["Content-Type"] == "application/json"
        assert json.loads(body) == {"status": "starting"}
        assert "Retry-After" not in headers

    @pytest.mark.parametrize(
        ("method", "path"),
        [
            ("GET", "/api/v1/status"),
            ("GET", "/"),
            ("POST", "/api/v1/services"),
            ("POST", "/health"),
            ("DELETE", "/health"),
            ("GET", "/health/"),
            ("GET", "/health?x=1"),
        ],
    )
    def test_everything_else_is_503_with_retry_after(self, method: str, path: str) -> None:
        status, headers, body = answer(method, path)
        assert status == 503
        assert headers["Retry-After"] == "5"
        assert json.loads(body) == {"detail": "Demo is starting. Retry in a few seconds."}

    def test_content_length_matches_the_body(self) -> None:
        _, headers, body = answer("GET", "/nope")
        assert headers["Content-Length"] == str(len(body))


@pytest.fixture
def responder() -> Iterator[tuple[WaitingResponder, int]]:
    port = _free_port()
    running = WaitingResponder()
    running.start(HOST, port)
    yield running, port
    running.stop()


class TestRunning:
    def test_serves_health_and_503(self, responder: tuple[WaitingResponder, int]) -> None:
        _, port = responder
        base = f"http://{HOST}:{port}"
        health = httpx.get(f"{base}/health")
        assert health.status_code == 200 and health.json() == {"status": "starting"}
        other = httpx.post(f"{base}/api/v1/services", json={"name": "x"})
        assert other.status_code == 503 and other.headers["retry-after"] == "5"
        head = httpx.head(f"{base}/health")
        assert head.status_code == 200 and head.content == b""

    def test_logs_nothing_per_request(
        self,
        responder: tuple[WaitingResponder, int],
        caplog: pytest.LogCaptureFixture,
        capfd: pytest.CaptureFixture[str],
    ) -> None:
        _, port = responder
        caplog.set_level(logging.DEBUG)
        httpx.get(f"http://{HOST}:{port}/health")
        httpx.get(f"http://{HOST}:{port}/x")
        with socket.create_connection((HOST, port)) as raw:  # a malformed request
            raw.sendall(b"NONSENSE\r\n\r\n")
            raw.recv(1024)
        server_side = [r for r in caplog.records if not r.name.startswith(("httpx", "httpcore"))]
        assert server_side == []
        assert capfd.readouterr().err == ""  # BaseHTTPRequestHandler logs to stderr

    def test_stop_frees_the_port(self) -> None:
        port = _free_port()
        running = WaitingResponder()
        running.start(HOST, port)
        httpx.get(f"http://{HOST}:{port}/health")
        running.stop()
        with socket.socket() as sock:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)  # as uvicorn does
            sock.bind((HOST, port))
        with pytest.raises(httpx.ConnectError):
            httpx.get(f"http://{HOST}:{port}/health")

    def test_stop_is_idempotent_and_safe_before_start(self) -> None:
        idle = WaitingResponder()
        idle.stop()
        port = _free_port()
        idle.start(HOST, port)
        idle.stop()
        idle.stop()

    def test_a_port_in_use_is_refused_with_the_message(self) -> None:
        with socket.socket() as busy:
            busy.bind((HOST, 0))
            busy.listen()
            port = busy.getsockname()[1]
            with pytest.raises(ResponderError) as raised:
                WaitingResponder().start(HOST, port)
        assert str(raised.value).startswith(f"Demo mode could not listen on port {port}: ")
