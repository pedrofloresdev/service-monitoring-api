"""The in-memory rate limiter (spec 003b RF-4, RF-5, RF-11; plan §4.3, §7.2).

Each client has two sliding windows (general and write) holding the times of its accepted
requests, at most one per allowed request, so memory per client is bounded. Clients are kept
in order of their last request, so the one idle longest is dropped first at the maximum.

`check` does in-memory work only, under its own lock: it never waits for the database or the
cap step, and every request is accepted or rejected at once (RNF-2).
"""

from __future__ import annotations

import threading
from collections import OrderedDict, deque
from dataclasses import dataclass

from app.core.demo_settings import RateConfig
from app.services.rate_rules import prune, retry_after


@dataclass(frozen=True)
class Decision:
    allowed: bool
    exceeded: tuple[tuple[str, int, int], ...] = ()  # (name, limit, window), general first
    retry_after: int = 0


class RateLimiter:
    def __init__(self, config: RateConfig) -> None:
        self.config = config
        self._lock = threading.Lock()
        self._clients: OrderedDict[str, tuple[deque[float], deque[float]]] = OrderedDict()

    @property
    def tracked(self) -> int:
        return len(self._clients)

    def counters(self, client: str) -> tuple[deque[float], deque[float]] | None:
        return self._clients.get(client)

    def check(self, client: str, is_write: bool, now: float) -> Decision:
        """Accept (and count) or reject a counted request at once."""
        config = self.config
        with self._lock:
            counters = self._clients.get(client)
            if counters is None:
                if len(self._clients) >= config.max_clients:
                    self._clients.popitem(last=False)  # tracked longest without a request
                counters = (
                    deque(maxlen=config.general_limit),
                    deque(maxlen=config.write_limit),
                )
                self._clients[client] = counters
            else:
                self._clients.move_to_end(client)  # any request refreshes recency
            general, write = counters
            prune(general, now, config.general_window)
            if is_write:
                prune(write, now, config.write_window)
            exceeded: list[tuple[str, int, int, float]] = []
            if len(general) >= config.general_limit:
                exceeded.append(
                    ("general", config.general_limit, config.general_window, general[0])
                )
            if is_write and len(write) >= config.write_limit:  # both evaluated for a write
                exceeded.append(("write", config.write_limit, config.write_window, write[0]))
            if exceeded:
                return Decision(  # nothing is counted (RF-5)
                    allowed=False,
                    exceeded=tuple((name, limit, window) for name, limit, window, _ in exceeded),
                    retry_after=max(
                        retry_after(oldest, now, window) for _, _, window, oldest in exceeded
                    ),
                )
            general.append(now)
            if is_write:
                write.append(now)
            return Decision(allowed=True)

    def sweep(self, now: float) -> int:
        """Drop clients whose windows hold no requests; returns how many were dropped."""
        config = self.config
        with self._lock:
            idle = []
            for client, (general, write) in self._clients.items():
                prune(general, now, config.general_window)
                prune(write, now, config.write_window)
                if not general and not write:
                    idle.append(client)
            for client in idle:
                del self._clients[client]
            return len(idle)


# Set at startup while demo mode is on; None means no rate limiting (RF-14).
limiter: RateLimiter | None = None
