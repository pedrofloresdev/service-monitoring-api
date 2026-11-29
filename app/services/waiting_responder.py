"""The waiting responder (spec 003d amendment 1, RF-5a).

While the start command waits for the demo lock and runs the migrations, this tiny server
answers on the server's port: `/health` says "starting" (200), everything else gets 503 with
`Retry-After`. A start-first platform then sees the new instance as healthy and stops the
old one, which releases the lock as it stops.

It reads no request body, keeps no state about clients and logs nothing about them
(003b RF-12). It runs in daemon threads, so it never delays the lock, the heartbeat or a
stop signal.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

STARTING_BODY = {"status": "starting"}
WAIT_BODY = {"detail": "Demo is starting. Retry in a few seconds."}
RETRY_AFTER = "5"
HEALTH_METHODS = frozenset({"GET", "HEAD"})


class ResponderError(Exception):
    """The port couldn't be bound (RF-5a)."""


def answer(method: str, path: str) -> tuple[int, dict[str, str], bytes]:
    """Status, headers and body for one request (pure)."""
    if path == "/health" and method in HEALTH_METHODS:
        status, payload, extra = 200, STARTING_BODY, {}
    else:
        status, payload, extra = 503, WAIT_BODY, {"Retry-After": RETRY_AFTER}
    body = json.dumps(payload).encode()
    headers = {"Content-Type": "application/json", "Content-Length": str(len(body)), **extra}
    return status, headers, body


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _respond(self) -> None:
        status, headers, body = answer(self.command, self.path)
        self.send_response(status)
        for name, value in headers.items():
            self.send_header(name, value)
        self.send_header("Connection", "close")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)
        self.close_connection = True

    do_GET = do_HEAD = do_POST = do_PUT = do_PATCH = do_DELETE = do_OPTIONS = _respond

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        """Log nothing: no client addresses (003b RF-12)."""

    def log_error(self, format: str, *args: Any) -> None:  # noqa: A002
        """Log nothing about malformed requests either."""


class _Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


class WaitingResponder:
    def __init__(self) -> None:
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    def start(self, host: str, port: int) -> None:
        try:
            self._server = _Server((host, port), _Handler)
        except OSError as exc:
            reason = exc.strerror or str(exc)
            raise ResponderError(f"Demo mode could not listen on port {port}: {reason}") from exc
        self._thread = threading.Thread(
            target=self._server.serve_forever,
            kwargs={"poll_interval": 0.1},
            name="demo-waiting-responder",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Stop serving and free the port; safe to call more than once, or before start."""
        server, thread = self._server, self._thread
        self._server = self._thread = None
        if server is None:
            return
        server.shutdown()
        server.server_close()
        if thread is not None:
            thread.join(timeout=2)
