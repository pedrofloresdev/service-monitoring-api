"""Spec 005 on PostgreSQL: boundary, statement timeout, the cross-process claim and
concurrency (RF-6, RF-8, RF-11, RF-16, RNF-3; plan §10)."""

import logging
import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, func, select, text
from sqlalchemy.orm import Session

from app.api.v1.metrics import get_service_metrics
from app.core.demo_settings import DemoConfig
from app.db.models.metrics import Metric
from app.db.models.services import Service
from app.services import retention
from app.services.demo_reset import run_reset_transaction
from app.services.demo_rules import SeedDefinition
from app.services.retention import CleanupConfig, run_cleanup, try_claim
from app.services.retention_rules import Outcome, cutoff
from tests.postgres.conftest import AlembicRunner

pytestmark = pytest.mark.postgres

NOW = datetime.now(UTC).replace(microsecond=500000)
CUT = cutoff(NOW, 30)
DEMO = DemoConfig(
    seeds=(SeedDefinition("Seed", "https://seed.example/", 200, 60),),
    global_cap=20,
    per_host_cap=3,
    min_interval=300,
)


@pytest.fixture
def url(make_database: Callable[[], str], alembic: AlembicRunner) -> str:
    database = make_database()
    result = alembic(database, "upgrade", "head")
    assert result.returncode == 0, result.output
    return database


@pytest.fixture
def engine(url: str) -> Iterator[Engine]:
    eng = create_engine(url)
    yield eng
    eng.dispose()


def config(**overrides: Any) -> CleanupConfig:
    values: dict[str, Any] = {
        "retention_days": 30,
        "interval_seconds": 3600.0,
        "batch_size": 1000,
        "pause_seconds": 0.0,
        "statement_timeout_seconds": 30,
    }
    return CleanupConfig(**{**values, **overrides})


def run(engine: Engine, cfg: CleanupConfig | None = None, **kwargs: Any) -> Any:
    options: dict[str, Any] = {
        "clock": lambda: NOW,
        "monotonic": time.monotonic,
        "stopped": lambda: False,
        "wait": lambda s: False,
    }
    return run_cleanup(engine, cfg or config(), **{**options, **kwargs})


def service(engine: Engine, name: str, origin: str = "ordinary") -> int:
    with Session(engine) as db:
        svc = Service(name=name, url=f"https://{name}.example/", origin=origin)
        db.add(svc)
        db.commit()
        return svc.id


def checks(engine: Engine, service_id: int, times: list[datetime]) -> None:
    with Session(engine) as db:
        db.add_all(Metric(service_id=service_id, status="UP", checked_at=t) for t in times)
        db.commit()


def expired(n: int) -> list[datetime]:
    return [CUT - timedelta(minutes=i + 1) for i in range(n)]


def stored(engine: Engine) -> list[datetime]:
    with Session(engine) as db:
        return list(db.scalars(select(Metric.checked_at).order_by(Metric.checked_at)))


def lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == retention.__name__]


def test_the_cutoff_is_exact_to_the_microsecond(engine: Engine) -> None:
    sid = service(engine, "boundary")
    keep = [CUT, CUT + timedelta(microseconds=1)]
    checks(engine, sid, [CUT - timedelta(microseconds=1), *keep])
    result = run(engine)
    assert result.outcome is Outcome.COMPLETED and result.deleted == 1
    assert stored(engine) == keep


def test_statement_timeout_fails_the_run_with_the_error_type(
    engine: Engine, url: str, caplog: pytest.LogCaptureFixture
) -> None:
    sid = service(engine, "slow")
    checks(engine, sid, expired(5))
    blocker = create_engine(url)
    with blocker.connect() as conn, caplog.at_level(logging.INFO):
        conn.execute(text("BEGIN"))
        conn.execute(text("LOCK TABLE metrics IN ACCESS EXCLUSIVE MODE"))
        started = time.monotonic()
        result = run(engine, config(statement_timeout_seconds=1))
        elapsed = time.monotonic() - started
        conn.execute(text("ROLLBACK"))
    blocker.dispose()
    assert result.outcome is Outcome.FAILED and result.error_type == "OperationalError"
    assert 1 <= elapsed < 10
    assert lines(caplog)[-1].endswith("error=OperationalError")
    assert len(stored(engine)) == 5


class TestClaim:
    def test_a_second_process_skips_without_a_start_line(
        self, engine: Engine, url: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        other = create_engine(url)
        with other.connect() as holder, caplog.at_level(logging.INFO):
            assert try_claim(holder)
            assert run(engine) is None
        other.dispose()
        assert lines(caplog) == ["Metrics cleanup skipped: another process is running one"]

    def test_two_runs_at_once_one_runs_and_one_skips(self, engine: Engine, url: str) -> None:
        sid = service(engine, "busy")
        checks(engine, sid, expired(3000))
        other = create_engine(url)
        gate = threading.Event()
        results: dict[str, Any] = {}

        def slow_wait(seconds: float) -> bool:
            gate.wait(5)  # the first run holds the claim between its batches
            return False

        def first() -> None:
            results["first"] = run(engine, config(batch_size=1000), wait=slow_wait)

        thread = threading.Thread(target=first)
        thread.start()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            with Session(engine) as db:
                if (db.scalar(select(func.count()).select_from(Metric)) or 0) < 3000:
                    break
            time.sleep(0.05)
        results["second"] = run(other)
        gate.set()
        thread.join(10)
        other.dispose()
        assert results["second"] is None
        assert results["first"].outcome is Outcome.COMPLETED
        assert results["first"].deleted == 3000

    def test_the_claim_ends_with_the_holders_session(self, engine: Engine, url: str) -> None:
        other = create_engine(url)
        with other.connect() as holder:
            assert try_claim(holder)
            pid = holder.execute(text("SELECT pg_backend_pid()")).scalar()
            holder.commit()
            with engine.connect() as admin:
                admin.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
                admin.commit()
            time.sleep(0.2)
            result = run(engine)
        other.dispose()
        assert result is not None and result.outcome is Outcome.COMPLETED

    def test_the_claim_is_released_after_a_run(self, engine: Engine, url: str) -> None:
        assert run(engine) is not None  # its pooled connection stays open afterwards
        other = create_engine(url)
        with other.connect() as conn:
            assert try_claim(conn)  # another session can take it: the run released it
        other.dispose()


@pytest.mark.parametrize("repetition", range(20))
def test_cleanup_alongside_deletes_resets_and_checks(engine: Engine, repetition: int) -> None:
    doomed = service(engine, f"doomed{repetition}")
    visitor = service(engine, f"visitor{repetition}", origin="visitor")
    keeper = service(engine, f"keeper{repetition}")
    for sid in (doomed, visitor, keeper):
        checks(engine, sid, expired(400))
    errors: dict[str, BaseException] = {}
    outcome: dict[str, Any] = {}
    start = threading.Barrier(4)

    def guarded(name: str, work: Callable[[], Any]) -> Callable[[], None]:
        def target() -> None:
            start.wait(5)
            try:
                work()
            except BaseException as exc:  # recorded and asserted below
                errors[name] = exc

        return target

    def cleanup() -> None:
        outcome["cleanup"] = run(engine, config(batch_size=100))

    def delete_service() -> None:
        with Session(engine) as db:
            db.execute(text("DELETE FROM services WHERE id = :i"), {"i": doomed})
            db.commit()

    def reset() -> None:
        with Session(engine) as db:
            run_reset_transaction(db, DEMO, NOW, max_seconds=30, lock_check=lambda: True)

    def insert_checks() -> None:
        for _ in range(20):
            checks(engine, keeper, [datetime.now(UTC)])

    threads = [
        threading.Thread(target=guarded("cleanup", cleanup)),
        threading.Thread(target=guarded("delete", delete_service)),
        threading.Thread(target=guarded("reset", reset)),
        threading.Thread(target=guarded("checks", insert_checks)),
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)
    assert not {k: v for k, v in errors.items() if k != "cleanup"}, errors
    assert "cleanup" not in errors
    assert outcome["cleanup"].outcome in (Outcome.COMPLETED, Outcome.FAILED)
    with Session(engine) as db:
        assert db.get(Service, doomed) is None
        assert db.get(Service, visitor) is None


def test_metrics_endpoint_after_a_cleanup_counts_stored_checks_only(engine: Engine) -> None:
    sid = service(engine, "history")
    recent = [NOW - timedelta(days=d) for d in range(1, 4)]
    checks(engine, sid, expired(10) + recent)
    run(engine, clock=lambda: datetime.now(UTC))
    with Session(engine) as db:
        page = get_service_metrics(sid, limit=100, offset=0, hours=8760, db=db)
    assert page.total == 3 and len(page.items) == 3


def test_a_timeout_after_committed_batches_reports_them(engine: Engine, url: str) -> None:
    """Finding 1 on PostgreSQL: the third batch hits the statement timeout."""
    sid = service(engine, "midway")
    checks(engine, sid, expired(500))
    blocker = create_engine(url)
    holder = blocker.connect()
    pauses: list[float] = []

    def wait(seconds: float) -> bool:
        pauses.append(seconds)
        if len(pauses) == 2:  # after two committed batches, lock the table
            holder.execute(text("BEGIN"))
            holder.execute(text("LOCK TABLE metrics IN ACCESS EXCLUSIVE MODE"))
        return False

    try:
        result = run(engine, config(batch_size=100, statement_timeout_seconds=1), wait=wait)
    finally:
        holder.execute(text("ROLLBACK"))
        holder.close()
        blocker.dispose()
    assert result.outcome is Outcome.FAILED and result.deleted == 200
    assert len(stored(engine)) == 300


def test_a_failure_right_after_the_claim_releases_it(engine: Engine, url: str) -> None:
    """Finding 3: the claim is taken, then something fails before the batches."""
    real = retention.try_claim

    def claim_then_fail(conn: Any) -> bool:
        real(conn)
        raise RuntimeError("commit failed")

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(retention, "try_claim", claim_then_fail)
        result = run(engine)
    assert result.outcome is Outcome.FAILED
    other = create_engine(url)
    with other.connect() as conn:
        assert try_claim(conn)  # not left held on the pooled connection
    other.dispose()
