"""The rate-limit middleware (spec 003b RF-4, RF-6 to RF-8, RF-12 to RF-14; plan §7.1, §7.4).

Pure ASGI and outermost among the application's middleware, so a 429 is produced before
routing, error handling and 003c's write gate (RF-7). Client addresses never reach a log.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable

from starlette.types import ASGIApp, Receive, Scope, Send

from app.core.demo_settings import RateConfig
from app.services import rate_limiter
from app.services.rate_limiter import Decision
from app.services.rate_rules import (
    classify,
    client_key,
    exceeded_message,
    select_forwarded,
    strip_zone,
)

logger = logging.getLogger(__name__)

STATE_KEY = "demo_client"  # request.state.demo_client: the client key, for the per-client cap
INVALID_WARNING_INTERVAL = 60.0

clock: Callable[[], float] = time.monotonic
_last_invalid_warning = float("-inf")


def _warn_invalid_entry() -> None:
    """At most once a minute, and never with the address (RF-8, RF-12)."""
    global _last_invalid_warning
    now = clock()
    if now - _last_invalid_warning >= INVALID_WARNING_INTERVAL:
        _last_invalid_warning = now
        logger.warning("Ignored an invalid X-Forwarded-For entry; using the connection address")


def resolve_address(scope: Scope, config: RateConfig) -> str | None:
    """The client address (RF-8): the connection address, or an X-Forwarded-For entry."""
    peer = scope.get("client")
    connection = strip_zone(str(peer[0])) if peer else None
    if config.proxy_hops == 0:
        return connection  # X-Forwarded-For is ignored
    lines = [
        value.decode("latin-1") for name, value in scope["headers"] if name == b"x-forwarded-for"
    ]
    selected, invalid = select_forwarded(lines, config.proxy_hops, config.max_forwarded)
    if invalid:
        _warn_invalid_entry()
    return selected or connection


async def _send_429(scope: Scope, send: Send, decision: Decision) -> None:
    body = json.dumps(
        {"detail": exceeded_message(decision.exceeded, decision.retry_after)},
        separators=(",", ":"),
    ).encode()
    await send(
        {
            "type": "http.response.start",
            "status": 429,
            "headers": [
                (b"content-type", b"application/json"),
                (b"retry-after", str(decision.retry_after).encode()),
                (b"content-length", str(len(body)).encode()),
            ],
        }
    )
    await send({"type": "http.response.body", "body": b"" if scope["method"] == "HEAD" else body})


class RateLimitMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        current = rate_limiter.limiter
        if current is None or scope["type"] != "http":  # demo mode off (RF-14), non-HTTP
            await self.app(scope, receive, send)
            return
        kind = classify(scope["method"], scope["path"])
        if kind == "liveness":
            await self.app(scope, receive, send)
            return
        try:
            config = current.config
            client = client_key(resolve_address(scope, config), config.ipv6_prefix)
            # Set before counting: if the check fails, the per-client cap (RF-9) still applies.
            scope.setdefault("state", {})[STATE_KEY] = client
            decision = current.check(client, kind == "write", clock())
        except Exception as exc:  # fail open (RF-13); the error text may hold the address
            logger.error(
                "Rate limiter failed (%s); request processed without rate limiting",
                type(exc).__name__,
            )
            await self.app(scope, receive, send)
            return
        if not decision.allowed:
            await _send_429(scope, send, decision)
            return
        await self.app(scope, receive, send)  # already counted (RF-5)
