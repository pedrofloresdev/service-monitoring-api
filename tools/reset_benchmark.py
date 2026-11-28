"""Spec 003c RNF-3 benchmark: one demo reset at maximum size on PostgreSQL.

Usage (with `docker compose up -d db`):

    TEST_POSTGRES_URL=postgresql://postgres:postgres@localhost:5432/postgres \\
        python -m tools.reset_benchmark

It builds a temporary database with the migrations, adds 20 visitor services with one day
of checks every 300 s (288 each) plus seeded services with a week of history, times one
reset with the default maximum duration, and drops the database. It is a measurement, not a
test: the target is under 2 seconds.
"""

from __future__ import annotations

import os
import sys
import time
from datetime import UTC, datetime, timedelta

# Importing the app builds its settings, which need a DATABASE_URL; the benchmark uses its own.
os.environ.setdefault("DATABASE_URL", "sqlite://")

from sqlalchemy import create_engine, insert  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app.core.demo_settings import DemoConfig  # noqa: E402
from app.db.models.metrics import Metric  # noqa: E402
from app.db.models.services import Service  # noqa: E402
from app.services.demo_reset import run_reset_transaction  # noqa: E402
from app.services.demo_rules import SeedDefinition  # noqa: E402
from tools.schema_check import ENV_VAR, SETUP_HELP, run_alembic, temporary_database  # noqa: E402

VISITOR_SERVICES = 20
VISITOR_CHECKS = 288  # one day at 300 s
SEEDS = 5
SEED_CHECKS = 2016  # one week at 300 s
DEFAULT_MAX_SECONDS = 30


def _checks(service_id: int, count: int, start: datetime) -> list[dict[str, object]]:
    return [
        {
            "service_id": service_id,
            "status": "UP",
            "status_code": 200,
            "response_time_ms": 42.0,
            "checked_at": start + timedelta(seconds=300 * i),
        }
        for i in range(count)
    ]


def benchmark(database_url: str) -> tuple[float, int, int]:
    """Fill the database and time one reset. Returns (seconds, services, checks deleted)."""
    seeds = tuple(
        SeedDefinition(f"Seed {i}", f"https://seed-{i}.example/", 200, 60) for i in range(SEEDS)
    )
    demo = DemoConfig(seeds=seeds, global_cap=VISITOR_SERVICES, per_host_cap=3, min_interval=300)
    engine = create_engine(database_url)
    factory = sessionmaker(bind=engine)
    start = datetime.now(UTC) - timedelta(days=7)
    try:
        with factory() as db:
            services = [
                Service(name=s.name, url=s.url, origin="seeded", check_interval=60) for s in seeds
            ] + [
                Service(name=f"v{i}", url=f"https://v{i}.example/", origin="visitor")
                for i in range(VISITOR_SERVICES)
            ]
            db.add_all(services)
            db.flush()
            rows: list[dict[str, object]] = []
            for service in services:
                count = SEED_CHECKS if service.origin == "seeded" else VISITOR_CHECKS
                rows.extend(_checks(service.id, count, start))
            db.execute(insert(Metric), rows)
            db.commit()
        with factory() as db:
            started = time.perf_counter()
            result = run_reset_transaction(
                db,
                demo,
                datetime.now(UTC).replace(minute=0, second=0, microsecond=0),
                max_seconds=DEFAULT_MAX_SECONDS,
                lock_check=lambda: True,
            )
            elapsed = time.perf_counter() - started
        return elapsed, result.visitor_services, result.checks
    finally:
        engine.dispose()


def main() -> int:
    admin_url = os.environ.get(ENV_VAR)
    if not admin_url:
        print(SETUP_HELP, file=sys.stderr)
        return 2
    with temporary_database(admin_url, "reset_benchmark") as database_url:
        migrated = run_alembic(["upgrade", "head"], database_url)
        if migrated.returncode != 0:
            print(migrated.stdout + migrated.stderr, file=sys.stderr)
            return 1
        elapsed, services, checks = benchmark(database_url)
    print(
        f"Reset at maximum size: {elapsed:.3f} s "
        f"({services} visitor services and {checks} checks deleted; "
        f"{SEEDS} seeds with {SEED_CHECKS} checks each kept)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
