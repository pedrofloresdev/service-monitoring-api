"""Spec 003b RNF-5 benchmark: the rate limiter's added cost and memory, in process.

Usage: `python -m tools.rate_benchmark`

1. Time per request of the limit check (client resolution + counting) over 100,000 requests
   from 10,000 clients, reported at the 95th percentile (target: under 1 ms).
2. Memory growth with 10,000 distinct clients, each filling its windows at the default limits
   (target: under 50 MB), and the tracked counters after the windows pass (target: empty).

It is a measurement, not a test.
"""

from __future__ import annotations

import os
import random
import time
import tracemalloc

# Importing the app builds its settings, which need a DATABASE_URL; no database is used.
os.environ.setdefault("DATABASE_URL", "sqlite://")

from app.core.demo_settings import RateConfig  # noqa: E402
from app.services.rate_limiter import RateLimiter  # noqa: E402
from app.services.rate_middleware import resolve_address  # noqa: E402
from app.services.rate_rules import client_key  # noqa: E402

DEFAULTS = RateConfig(60, 60, 10, 60, 3, 0, 100, 64, 10000)
CLIENTS = 10_000
REQUESTS = 100_000


def _address(i: int) -> str:
    return f"10.{i // 65536 % 256}.{i // 256 % 256}.{i % 256}"


def p95_microseconds() -> float:
    limiter = RateLimiter(DEFAULTS)
    rng = random.Random(3)
    samples: list[int] = []
    now = 0.0
    for _ in range(REQUESTS):
        scope = {"client": (_address(rng.randrange(CLIENTS)), 50000), "headers": []}
        now += 0.001
        started = time.perf_counter_ns()
        key = client_key(resolve_address(scope, DEFAULTS), DEFAULTS.ipv6_prefix)
        limiter.check(key, rng.random() < 0.2, now)
        samples.append(time.perf_counter_ns() - started)
    samples.sort()
    return samples[int(len(samples) * 0.95)] / 1000


def memory_megabytes() -> tuple[float, int, int]:
    """Memory growth with full windows, and clients tracked before and after the sweep."""
    tracemalloc.start()
    before = tracemalloc.get_traced_memory()[0]
    limiter = RateLimiter(DEFAULTS)
    for i in range(CLIENTS):
        key = _address(i)
        for n in range(DEFAULTS.general_limit):
            limiter.check(key, n < DEFAULTS.write_limit, 1.0 + n * 0.01)
    grown = (tracemalloc.get_traced_memory()[0] - before) / (1024 * 1024)
    tracked = limiter.tracked
    limiter.sweep(1.0 + max(DEFAULTS.general_window, DEFAULTS.write_window) + 1)
    tracemalloc.stop()
    return grown, tracked, limiter.tracked


def main() -> int:
    p95 = p95_microseconds()
    grown, tracked, after = memory_megabytes()
    print(f"Limit check per request: p95 {p95:.1f} µs ({REQUESTS} requests, {CLIENTS} clients)")
    print(
        f"Memory with {tracked} clients at full default windows: {grown:.1f} MB; "
        f"clients tracked after the windows pass and a sweep: {after}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
