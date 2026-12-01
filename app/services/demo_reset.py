"""The periodic demo reset (spec 003c RF-4 to RF-9, RF-11, RF-13; plan §7.2 to §7.5)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, Literal, Protocol, TypeVar

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.orm import Session, sessionmaker

from app.core import runtime
from app.core.demo_settings import DemoConfig, ResetConfig
from app.db.models.demo_state import DEMO_STATE_ID, DemoState
from app.db.models.metrics import Metric
from app.db.models.services import Service, ServiceOrigin
from app.services.demo_reset_rules import (
    ResetState,
    as_utc,
    clock_moved_back,
    current_slot,
    demo_notice,
    format_utc,
    is_due,
    next_reset_at,
)
from app.services.demo_seeding import apply_seed_plan
from app.services.retention import batch_turn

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


# -- the coordinator ----------------------------------------------------------------------

Trigger = Literal["startup", "slot", "poll", "retry"]


class Gate(Protocol):
    def close(self) -> None: ...

    def open(self) -> None: ...

    def drain(self, timeout: float) -> bool: ...


@dataclass(frozen=True)
class Outcome:
    ran: bool
    ok: bool = False
    first_check_ids: list[int] = field(default_factory=list)


SKIPPED = Outcome(ran=False)


def failure_reason(exc: BaseException) -> str:
    """A short reason for the log (plan §5); never includes data or credentials."""
    if isinstance(exc, ResetFailed):
        return exc.reason
    if isinstance(exc, DBAPIError):
        if getattr(exc.orig, "pgcode", None) == "57014":
            return "statement timeout"
        if exc.connection_invalidated or "server closed the connection unexpectedly" in str(
            exc.orig
        ):
            return "stalled in transaction"  # ended by the idle-in-transaction timeout
        return type(exc.orig).__name__
    return type(exc).__name__


def _default_reconcile(first_check_ids: list[int]) -> None:
    from app.workers.scheduler import reconcile_schedules

    reconcile_schedules(first_check_ids)


def _no_retry_scheduler(at: datetime) -> None:
    """Until the demo jobs start; start_demo_jobs schedules a pending retry itself."""


class ResetCoordinator:
    """Decides when a reset runs and runs it (plan §4.3, §7.2, §7.5).

    `check_due` is the only entry point, for every trigger. A non-blocking lock makes sure at
    most one reset, or one clock-back replacement, runs at a time (RF-6, RF-11).
    """

    def __init__(
        self,
        *,
        demo: DemoConfig,
        config: ResetConfig,
        session_factory: sessionmaker[Session],
        gate: Gate,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        monotonic: Callable[[], float] = time.monotonic,
        lock_check: Callable[[], bool] = runtime.demo_lock_is_held,
        reconcile: Callable[[list[int]], None] = _default_reconcile,
        schedule_retry: Callable[[datetime], None] = _no_retry_scheduler,
        last_slot: datetime | None = None,
    ) -> None:
        self.config = config
        self._demo = demo
        self._session_factory = session_factory
        self._gate = gate
        self._clock = clock
        self._monotonic = monotonic
        self._lock_check = lock_check
        self._reconcile = reconcile
        self.schedule_retry = schedule_retry
        self.last_slot = last_slot
        self.state: ResetState = "idle"
        self.retry_at: datetime | None = None
        self.reconcile_pending = False
        self.on_committed: list[Callable[[], None]] = []  # spec 003b registers here
        self._turn = threading.Lock()

    def _current(self, now: datetime) -> datetime:
        return current_slot(now, self.config.anchor_minutes, self.config.interval_hours)

    def check_due(self, trigger: Trigger, reconcile: bool = True) -> Outcome:
        if trigger in ("slot", "poll") and self.reconcile_pending:
            self._try_reconcile([])
        if not self._turn.acquire(blocking=False):
            return SKIPPED  # a reset is running: the next check after it decides
        try:
            now = as_utc(self._clock())
            if clock_moved_back(self.last_slot, now):
                self._replace_slot(self._current(now))
                return SKIPPED
            if self.state == "retry_pending" and trigger != "retry":
                if self.retry_at is not None and now < self.retry_at:
                    return SKIPPED  # the retry decides
                # The retry time has passed but the retry didn't run: its one-off job was
                # discarded as too late (a paused machine) or skipped while another trigger
                # held the turn. This trigger does the retry instead (RF-9).
            slot = self._current(now)
            if not is_due(self.last_slot, slot):
                self.state, self.retry_at = "idle", None
                return SKIPPED
            return self._reset(slot, reconcile)
        finally:
            self._turn.release()

    def _reset(self, slot: datetime, reconcile: bool) -> Outcome:
        self.state = "running"
        first_check_ids: list[int] = []
        ok = False
        # Spec 005 RF-10 (amends RF-8): wait for a metrics-cleanup batch in progress, which its
        # statement timeout bounds, before the timed part starts; no batch starts until the end.
        batch_turn.acquire()
        try:
            self._gate.close()
            try:
                wait = self.config.write_wait_seconds
                if not self._gate.drain(wait):
                    raise ResetFailed(f"writes still in progress after {wait} s")
                with self._session_factory() as db:
                    result = run_reset_transaction(
                        db,
                        self._demo,
                        slot,
                        max_seconds=self.config.max_seconds,
                        lock_check=self._lock_check,
                        monotonic=self._monotonic,
                    )
            except Exception as exc:
                failed_at = as_utc(self._clock())  # the delay counts from the failure
                self.retry_at = failed_at + timedelta(minutes=self.config.retry_minutes)
                self.state = "retry_pending"
                logger.error(
                    "Demo reset for slot %s failed (%s); retrying at %s",
                    format_utc(slot),
                    failure_reason(exc),
                    format_utc(self.retry_at),
                )
                self.schedule_retry(self.retry_at)
            else:
                ok = True
                first_check_ids = result.changed_ids
                self.last_slot, self.state, self.retry_at = slot, "idle", None
                logger.info(
                    "Demo reset completed for slot %s: %d visitor service(s) and %d check(s) "
                    "deleted; seeds: %d created, %d adopted",
                    format_utc(slot),
                    result.visitor_services,
                    result.checks,
                    result.created,
                    result.adopted,
                )
            if reconcile:  # after success and after failure (RF-5, RF-9)
                self._try_reconcile(first_check_ids)
            if ok:
                for callback in list(self.on_committed):  # in memory; after the commit only
                    try:
                        callback()
                    except Exception:
                        logger.exception("A demo-reset-committed callback failed")
        finally:
            try:
                self._gate.open()
            finally:
                batch_turn.release()
        return Outcome(ran=True, ok=ok, first_check_ids=first_check_ids)

    def _try_reconcile(self, first_check_ids: list[int]) -> None:
        try:
            self._reconcile(first_check_ids)
        except Exception:
            logger.exception("Schedule reconciliation failed; retrying at every poll")
            self.reconcile_pending = True
        else:
            self.reconcile_pending = False

    def _replace_slot(self, slot: datetime) -> None:
        """RF-11: the clock moved back. Store the current slot; run no reset."""
        logger.warning(
            "Last completed demo reset slot %s is later than now; replacing it with %s "
            "without resetting",
            format_utc(self.last_slot) if self.last_slot else "-",
            format_utc(slot),
        )
        try:
            with self._session_factory() as db:
                store_slot(db, slot)
                db.commit()
        except Exception:
            logger.exception("Storing the replaced demo reset slot failed")
            return
        self.last_slot = slot

    def notice(self, now: datetime) -> dict[str, str]:
        """The `GET /` fields, from memory only (RF-12)."""
        at = next_reset_at(
            now,
            self.last_slot,
            self.state,
            self.retry_at,
            self.config.anchor_minutes,
            self.config.interval_hours,
        )
        return {
            "demo_notice": demo_notice(self.config.interval_hours),
            "next_reset_at": format_utc(at),
        }


# Set at startup while demo mode is on; None means demo mode is off.
coordinator: ResetCoordinator | None = None
