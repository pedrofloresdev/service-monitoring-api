"""The periodic demo reset (spec 003c RF-4 to RF-9, RF-11, RF-13; plan §7.2 to §7.5)."""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any, TypeVar

from sqlalchemy import text
from sqlalchemy.orm import Session, sessionmaker

from app.core.demo_settings import DemoConfig
from app.db.models.demo_state import DEMO_STATE_ID, DemoState
from app.db.models.metrics import Metric
from app.db.models.services import Service, ServiceOrigin
from app.services.demo_reset_rules import as_utc
from app.services.demo_seeding import apply_seed_plan

logger = logging.getLogger(__name__)

T = TypeVar("T")


class ResetFailed(Exception):
    """A reset attempt failed; the database is as it was before it (RF-9)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class ResetResult:
    visitor_services: int
    checks: int
    created: int
    adopted: int
    changed_ids: list[int]  # seeded services created, adopted or reactivated: first checks


def load_last_completed_slot(session_factory: sessionmaker[Session]) -> datetime | None:
    with session_factory() as db:
        state = db.get(DemoState, DEMO_STATE_ID)
        if state is None or state.last_completed_slot is None:
            return None
        return as_utc(state.last_completed_slot)


def store_slot(db: Session, slot: datetime) -> None:
    """Upsert the last completed slot in the caller's transaction."""
    db.merge(DemoState(id=DEMO_STATE_ID, last_completed_slot=slot))
    db.flush()


def run_reset_transaction(
    db: Session,
    demo: DemoConfig,
    slot: datetime,
    *,
    max_seconds: int,
    lock_check: Callable[[], bool],
    monotonic: Callable[[], float] = time.monotonic,
) -> ResetResult:
    """Delete visitor data, re-apply the seeds and store the slot, all in one commit (RF-4).

    Every statement has a database-enforced timeout and the elapsed time is checked between
    statements, so the database is held for under twice `max_seconds` (RF-8). Any failure
    rolls everything back.
    """
    started: float | None = None

    def step(work: Callable[[], T]) -> T:
        nonlocal started
        now = monotonic()
        if started is None:
            started = now
        elif now - started > max_seconds:
            raise ResetFailed(f"exceeded {max_seconds} s")
        return work()

    try:
        if db.get_bind().dialect.name == "postgresql":
            for setting in ("statement_timeout", "idle_in_transaction_session_timeout"):
                step(partial(db.execute, text(f"SET LOCAL {setting} = '{int(max_seconds)}s'")))
        ids = step(
            lambda: [
                service_id
                for (service_id,) in db.query(Service.id).filter(
                    Service.origin == ServiceOrigin.VISITOR.value
                )
            ]
        )
        checks = visitor_services = 0
        if ids:  # checks are deleted explicitly, not through the database's cascade
            checks = step(lambda: _delete(db, Metric, Metric.service_id.in_(ids)))
            visitor_services = step(lambda: _delete(db, Service, Service.id.in_(ids)))
        seeds = step(lambda: apply_seed_plan(db, demo))
        step(lambda: store_slot(db, slot))
        step(lambda: None)  # one last elapsed-time check before the lock check and commit
        if not lock_check():  # 003d RF-7a: a fresh check, just before committing
            raise ResetFailed("demo lock not confirmed")
        db.commit()
    except BaseException:
        db.rollback()
        raise
    return ResetResult(visitor_services, checks, seeds.created, seeds.adopted, seeds.changed_ids)


def _delete(db: Session, model: Any, condition: Any) -> int:
    return int(db.query(model).filter(condition).delete(synchronize_session=False))
