"""Measure spec 005 RNF-1 and RNF-2 against the real app on a scratch PostgreSQL.

Usage:
    python -m tools.retention_bench --database-url postgresql://…/scratch [--port 8765]

The database must be an empty, throwaway PostgreSQL 15 database. Steps:
1. Migrate it, then load the RNF-1 dataset with SQL: 10 active services checked every 10 s,
   1,000,000 checks 40 to 75 days old and 100,000 from the last 11 days. The services point
   at a loopback address, so URL safety (spec 002) ends each check at once without any
   network, which stands in for a stub that answers at once.
2. Baseline: start `python -m app.serve` with a retention of 3650 days (nothing expired),
   sample `GET /health` and `GET /api/v1/status` once a second each for 2 minutes, stop it.
3. Cleanup: start it again with the default settings. Its start-up cleanup run begins at
   once. Sample the same way until the app logs the run's end line, then stop it.
4. Print each endpoint's p95 for both phases, the run's outcome, count and duration, and
   any service whose consecutive check times during the run are outside 10 s ± 2 s.

It never prints the database URL. It is a measurement tool, not a test.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

import httpx

from tools.live_checks import p95
from tools.schema_check import run_alembic

INTERVAL_SECONDS = 10
TOLERANCE_SECONDS = 2.0
BASELINE_SECONDS = 120
END_LINE = re.compile(
    r"Metrics cleanup (?P<outcome>completed|stopped early|stopped|failed): "
    r"deleted=(?P<deleted>\d+) cutoff=\S+ duration=(?P<duration>[0-9.]+)s"
)

LOAD_SQL = (
    "INSERT INTO services (name, url, expected_status, check_interval, is_active, origin, "
    "created_at) SELECT 'bench' || g, 'http://127.0.0.1:9/' || g, 200, 10, true, 'ordinary', "
    "now() FROM generate_series(1, :services) g",
    "INSERT INTO metrics (service_id, status, status_code, response_time_ms, checked_at) "
    "SELECT (g % :services) + (SELECT min(id) FROM services), 'UP', 200, 50 + (g % 100), "
    "now() - interval '40 days' - (g * interval '3.1104 seconds') "
    "FROM generate_series(1, :expired) g",
    "INSERT INTO metrics (service_id, status, status_code, response_time_ms, checked_at) "
    "SELECT (g % :services) + (SELECT min(id) FROM services), 'UP', 200, 50 + (g % 100), "
    "now() - (g * interval '9.5 seconds') FROM generate_series(1, :retained) g",
)


@dataclass(frozen=True)
class EndLine:
    outcome: str
    deleted: int
    duration_seconds: float


def parse_end_line(line: str) -> EndLine | None:
    match = END_LINE.search(line)
    if match is None:
        return None
    return EndLine(match["outcome"], int(match["deleted"]), float(match["duration"]))


def gap_violations(
    times_by_service: Mapping[int, Sequence[datetime]],
    interval: float = INTERVAL_SECONDS,
    tolerance: float = TOLERANCE_SECONDS,
) -> list[str]:
    """Consecutive check times outside interval ± tolerance, per service (RNF-1)."""
    problems: list[str] = []
    for service_id, times in sorted(times_by_service.items()):
        ordered = sorted(times)
        for earlier, later in zip(ordered, ordered[1:], strict=False):
            gap = (later - earlier).total_seconds()
            if abs(gap - interval) > tolerance:
                problems.append(f"service {service_id}: gap {gap:.1f} s at {later:%H:%M:%S}")
    return problems


def sample(client: httpx.Client, base: str, done: Callable[[], bool]) -> dict[str, list[float]]:
    """Once a second: one `GET /health` and one `GET /api/v1/status`, until `done()`."""
    timings: dict[str, list[float]] = {"/health": [], "/api/v1/status": []}
    while not done():
        tick = time.monotonic()
        for path, values in timings.items():
            started = time.perf_counter()
            response = client.get(f"{base}{path}")
            values.append(time.perf_counter() - started)
            if response.status_code != 200:
                raise RuntimeError(f"{path} returned {response.status_code}")
        time.sleep(max(0.0, 1.0 - (time.monotonic() - tick)))
    return timings


def report(phase: str, timings: Mapping[str, Sequence[float]]) -> str:
    parts = [
        f"{path} p95 {p95(values) * 1000:.0f} ms over {len(values)}"
        for path, values in timings.items()
    ]
    return f"{phase}: " + "; ".join(parts)


class App:
    """`python -m app.serve` in a child process; its log is read on a thread."""

    def __init__(self, database_url: str, port: int, extra: Mapping[str, str]) -> None:
        env = {**os.environ, "DATABASE_URL": database_url, "PORT": str(port), **extra}
        env.pop("DEMO_MODE", None)
        self.lines: list[str] = []
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "app.serve"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            self.lines.append(line.rstrip())

    def end_line(self) -> EndLine | None:
        for line in self.lines:
            parsed = parse_end_line(line)
            if parsed is not None:
                return parsed
        return None

    def wait_healthy(self, client: httpx.Client, base: str, timeout: float = 120) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                if client.get(f"{base}/health").status_code == 200:
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.5)
        raise RuntimeError("the app didn't answer /health")

    def stop(self) -> None:
        self.proc.terminate()
        self.proc.wait(30)


def _load(database_url: str, services: int, expired: int, retained: int) -> None:
    from sqlalchemy import create_engine, text

    result = run_alembic(("upgrade", "head"), database_url)
    if result.returncode != 0:
        raise SystemExit("migration failed")
    engine = create_engine(database_url)
    with engine.begin() as conn:
        params = {"services": services, "expired": expired, "retained": retained}
        for statement in LOAD_SQL:
            conn.execute(text(statement), params)
    engine.dispose()


def _check_times(database_url: str, start: datetime, end: datetime) -> dict[int, list[datetime]]:
    from sqlalchemy import create_engine, text

    engine = create_engine(database_url)
    with engine.connect() as conn:
        rows = conn.execute(
            text("SELECT service_id, checked_at FROM metrics WHERE checked_at BETWEEN :a AND :b"),
            {"a": start, "b": end},
        )
        times: dict[int, list[datetime]] = {}
        for service_id, checked_at in rows:
            times.setdefault(service_id, []).append(checked_at)
    engine.dispose()
    return times


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.retention_bench",
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--database-url", required=True, help="an empty, throwaway database")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--services", type=int, default=10)
    parser.add_argument("--expired", type=int, default=1_000_000)
    parser.add_argument("--retained", type=int, default=100_000)
    parser.add_argument("--baseline-seconds", type=int, default=BASELINE_SECONDS)
    parser.add_argument("--load-only", action="store_true", help="load the dataset and stop")
    args = parser.parse_args(argv)
    base = f"http://127.0.0.1:{args.port}"

    _load(args.database_url, args.services, args.expired, args.retained)
    print(f"loaded: {args.services} services, {args.expired} expired, {args.retained} retained")
    if args.load_only:
        return 0

    with httpx.Client(timeout=30) as client:
        app = App(args.database_url, args.port, {"METRICS_RETENTION_DAYS": "3650"})
        try:
            app.wait_healthy(client, base)
            until = time.monotonic() + args.baseline_seconds
            print(report("baseline", sample(client, base, lambda: time.monotonic() >= until)))
        finally:
            app.stop()

        app = App(args.database_url, args.port, {})
        try:
            app.wait_healthy(client, base)
            start = datetime.now().astimezone()
            timings = sample(client, base, lambda: app.end_line() is not None)
            end = datetime.now().astimezone()
        finally:
            app.stop()
    print(report("during cleanup", timings))
    print(f"run: {app.end_line()}")
    problems = gap_violations(_check_times(args.database_url, start, end))
    print("checks: all within 10 s ± 2 s" if not problems else "checks: " + "; ".join(problems))
    return 0


if __name__ == "__main__":
    sys.exit(main())
