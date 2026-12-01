"""One metrics-cleanup run (spec 005 RF-5 to RF-13; plan §4).

A run uses one pooled connection for its whole duration (RF-7). On PostgreSQL that
connection also holds a session advisory lock, so only one run is active per database
(RF-8), and each batch has a statement timeout (RF-11). Batches skip rows that another
transaction holds, so a run never waits on a service deletion or a demo reset.
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol

from sqlalchemy import Connection, Engine, delete, select, text

from app.db.models.metrics import Metric
from app.services.demo_lock_rules import lock_key
from app.services.retention_rules import (
    SKIP_LINE,
    Outcome,
    RunResult,
    budget_exhausted,
    cutoff,
    end_line,
    start_line,
)

logger = logging.getLogger(__name__)

# RF-10: held by a demo reset for its whole run, and by the cleanup for each batch.
batch_turn = threading.Lock()
TURN_SLICE_SECONDS = 0.5  # how often a run waiting for the turn re-checks stop and budget
CLAIM_NAME = "metrics-cleanup"


class Turn(Protocol):
    def acquire(self, blocking: bool = ..., timeout: float = ...) -> bool: ...
    def release(self) -> None: ...


@dataclass(frozen=True)
class CleanupConfig:
    retention_days: int
    interval_seconds: float
    batch_size: int
    pause_seconds: float
    statement_timeout_seconds: int


def config_from_settings(settings: Any) -> CleanupConfig:
    return CleanupConfig(
        retention_days=settings.METRICS_RETENTION_DAYS,
        interval_seconds=settings.METRICS_CLEANUP_INTERVAL_MINUTES * 60.0,
        batch_size=settings.METRICS_CLEANUP_BATCH_SIZE,
        pause_seconds=settings.METRICS_CLEANUP_BATCH_PAUSE_SECONDS,
        statement_timeout_seconds=settings.METRICS_CLEANUP_STATEMENT_TIMEOUT_SECONDS,
    )


def delete_batch(conn: Connection, cut: datetime, size: int) -> int:
    """Delete at most `size` checks strictly older than `cut`, oldest first (RF-5, RF-6)."""
    batch = (
        select(Metric.id)
        .where(Metric.checked_at < cut)
        .order_by(Metric.checked_at)
        .limit(size)
        .with_for_update(skip_locked=True)  # not emitted on SQLite
    )
    result = conn.execute(delete(Metric).where(Metric.id.in_(batch)))
    return int(result.rowcount)


def _claim_key(conn: Connection) -> int:
    return lock_key(CLAIM_NAME, conn.engine.url.database or "")


def try_claim(conn: Connection) -> bool:
    """RF-8: a session advisory lock; it ends with the session if the process dies."""
    got = conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": _claim_key(conn)}).scalar()
    conn.commit()
    return bool(got)


def release_claim(conn: Connection) -> None:
    conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": _claim_key(conn)})
    conn.commit()


def run_cleanup(
    engine: Engine,
    config: CleanupConfig,
    *,
    clock: Callable[[], datetime],
    monotonic: Callable[[], float],
    stopped: Callable[[], bool],
    wait: Callable[[float], bool],
    turn: Turn = batch_turn,
) -> RunResult | None:
    """Run once. Returns None for a skipped run (another process holds the claim)."""
    started = monotonic()
    deleted = 0
    cut: datetime | None = None
    outcome = Outcome.FAILED
    error: str | None = None
    try:
        with engine.connect() as conn:
            postgres = conn.dialect.name == "postgresql"
            if postgres and not try_claim(conn):
                logger.info(SKIP_LINE)
                return None
            try:
                cut = cutoff(clock(), config.retention_days)
                logger.info(start_line(cut))  # RF-13: before any deletion
                outcome, deleted = _batches(
                    conn, config, cut, postgres, started, monotonic, stopped, wait, turn
                )
            finally:
                if postgres:
                    _release(conn)
    except Exception as exc:  # RF-11: any error ends this run only
        outcome, error = Outcome.FAILED, type(exc).__name__
    if cut is None:  # failed before the start line: report the cutoff it would have used
        cut = cutoff(clock(), config.retention_days)
    result = RunResult(outcome, deleted, cut, monotonic() - started, error)
    level, line = end_line(result)
    logger.log(level, line)
    return result


def _batches(
    conn: Connection,
    config: CleanupConfig,
    cut: datetime,
    postgres: bool,
    started: float,
    monotonic: Callable[[], float],
    stopped: Callable[[], bool],
    wait: Callable[[float], bool],
    turn: Turn,
) -> tuple[Outcome, int]:
    deleted = 0

    def over_budget() -> bool:
        return budget_exhausted(started, monotonic(), config.interval_seconds)

    while True:
        if stopped():
            return Outcome.STOPPED, deleted
        if over_budget():
            return Outcome.STOPPED_EARLY, deleted
        if not turn.acquire(timeout=TURN_SLICE_SECONDS):  # a demo reset is running (RF-10)
            continue
        try:
            with conn.begin():
                if postgres:
                    timeout = int(config.statement_timeout_seconds)
                    conn.execute(text(f"SET LOCAL statement_timeout = '{timeout}s'"))
                count = delete_batch(conn, cut, config.batch_size)
        finally:
            turn.release()
        deleted += count
        if count < config.batch_size:
            return Outcome.COMPLETED, deleted
        if wait(config.pause_seconds):
            return Outcome.STOPPED, deleted


def _release(conn: Connection) -> None:
    try:
        if conn.in_transaction():
            conn.rollback()
        release_claim(conn)
    except Exception:  # the pool discards a broken connection, which ends the session
        conn.invalidate()
