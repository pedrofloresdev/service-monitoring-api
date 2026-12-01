"""The demo reset on SQLite (spec 003c RF-4 to RF-9, RF-11). PostgreSQL behaviour:
tests/postgres/test_demo_reset.py.
"""

from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core.demo_settings import DemoConfig
from app.db.base import Base
from app.db.models.demo_state import DemoState
from app.db.models.metrics import Metric
from app.db.models.services import Service
from app.services import demo_reset, demo_seeding
from app.services.demo_reset import ResetFailed, load_last_completed_slot, run_reset_transaction
from app.services.demo_rules import SeedDefinition

SLOT = datetime(2026, 11, 29, tzinfo=UTC)
SEEDS = (
    SeedDefinition("Seed A", "https://seed-a.example/", 200, 60),
    SeedDefinition("Seed B", "https://seed-b.example/", 200, 120),
    SeedDefinition("Seed C", "https://seed-c.example/", 200, 60),
    SeedDefinition("Seed D", "https://seed-d.example/", 200, 60),
)
DEMO = DemoConfig(seeds=SEEDS, global_cap=20, per_host_cap=3, min_interval=300)


@pytest.fixture
def factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    yield sessionmaker(bind=engine)
    engine.dispose()


def _service(db: Session, url: str, origin: str, *, active: bool = True, checks: int = 2) -> int:
    service = Service(name=url, url=url, origin=origin, is_active=active, check_interval=300)
    db.add(service)
    db.flush()
    for _ in range(checks):
        db.add(Metric(service_id=service.id, status="UP", status_code=200, response_time_ms=1.0))
    db.commit()
    return service.id


@pytest.fixture
def demo_data(factory: sessionmaker[Session]) -> dict[str, int]:
    with factory() as db:
        return {
            "visitor_1": _service(db, "https://v1.example/", "visitor"),
            "visitor_2": _service(db, "https://v2.example/", "visitor", checks=3),
            "ordinary": _service(db, "https://ordinary.example/", "ordinary"),
            "seeded": _service(db, "https://seed-a.example/", "seeded"),  # already seeded
            # An ordinary service with a seed's URL is adopted with its history. (A visitor
            # service with a seed's URL is deleted first, RF-4; adoption with history for those
            # happens at startup, where seeding runs before the catch-up reset, RF-2.)
            "adopted": _service(db, "https://seed-b.example/", "ordinary"),
            "inactive_seed": _service(db, "https://seed-c.example/", "seeded", active=False),
        }


def _snapshot(factory: sessionmaker[Session]) -> tuple[Any, ...]:
    with factory() as db:
        services = sorted(
            (s.id, s.url, s.origin, s.is_active, s.check_interval) for s in db.query(Service)
        )
        metrics = sorted((m.id, m.service_id) for m in db.query(Metric))
        state = [(s.id, s.last_completed_slot) for s in db.query(DemoState)]
        return services, metrics, state


def _run(
    factory: sessionmaker[Session],
    *,
    lock_check: Callable[[], bool] = lambda: True,
    monotonic: Callable[[], float] | None = None,
    max_seconds: int = 30,
) -> demo_reset.ResetResult:
    with factory() as db:
        kwargs: dict[str, Any] = {"max_seconds": max_seconds, "lock_check": lock_check}
        if monotonic is not None:
            kwargs["monotonic"] = monotonic
        return run_reset_transaction(db, DEMO, SLOT, **kwargs)


class TestResetTransaction:
    def test_visitor_services_and_their_checks_are_deleted(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        result = _run(factory)
        with factory() as db:
            remaining = {s.id for s in db.query(Service)}
            assert demo_data["visitor_1"] not in remaining
            assert demo_data["visitor_2"] not in remaining
            assert (
                db.query(Metric)
                .filter(Metric.service_id.in_([demo_data["visitor_1"], demo_data["visitor_2"]]))
                .count()
                == 0
            )
        assert (result.visitor_services, result.checks) == (2, 5)

    def test_seeded_and_ordinary_services_keep_their_checks(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        _run(factory)
        with factory() as db:
            for key in ("ordinary", "seeded", "adopted", "inactive_seed"):
                assert db.query(Metric).filter(Metric.service_id == demo_data[key]).count() == 2
            ordinary = db.get(Service, demo_data["ordinary"])
            assert ordinary is not None and ordinary.origin == "ordinary"

    def test_seeds_are_corrected_adopted_reactivated_and_created(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        result = _run(factory)
        with factory() as db:
            seeded = {s.url: s for s in db.query(Service).filter(Service.origin == "seeded")}
            assert set(seeded) == {s.url for s in SEEDS}
            assert all(s.is_active for s in seeded.values())
            assert seeded["https://seed-b.example/"].check_interval == 120
            assert seeded["https://seed-b.example/"].id == demo_data["adopted"]
            created = seeded["https://seed-d.example/"].id
        # First checks only for created, adopted-from-another-origin and reactivated rows.
        assert sorted(result.changed_ids) == sorted(
            [demo_data["adopted"], demo_data["inactive_seed"], created]
        )

    def test_visitor_service_on_a_seed_url_is_deleted_and_the_seed_created(
        self, factory: sessionmaker[Session]
    ) -> None:
        with factory() as db:
            visitor = _service(db, "https://seed-d.example/", "visitor")
        result = _run(factory)
        with factory() as db:
            seed = db.query(Service).filter(Service.url == "https://seed-d.example/").one()
            assert seed.origin == "seeded" and seed.id != visitor
            assert db.query(Metric).filter(Metric.service_id == visitor).count() == 0
        assert seed.id in result.changed_ids

    def test_slot_is_stored_in_the_same_commit(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        _run(factory)
        assert load_last_completed_slot(factory) == SLOT

    def test_slot_is_updated_by_a_later_reset(self, factory: sessionmaker[Session]) -> None:
        with factory() as db:
            db.add(DemoState(id=1, last_completed_slot=datetime(2026, 11, 28, tzinfo=UTC)))
            db.commit()
        _run(factory)
        assert load_last_completed_slot(factory) == SLOT

    def test_empty_slot_on_a_new_database(self, factory: sessionmaker[Session]) -> None:
        assert load_last_completed_slot(factory) is None

    def test_lock_not_confirmed_rolls_back(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        before = _snapshot(factory)
        with pytest.raises(ResetFailed, match="^demo lock not confirmed$"):
            _run(factory, lock_check=lambda: False)
        assert _snapshot(factory) == before

    def test_elapsed_time_over_the_maximum_rolls_back(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        ticks = iter([0.0, 1.0, 2.0, 31.0, 32.0, 33.0, 34.0])
        before = _snapshot(factory)
        with pytest.raises(ResetFailed, match="^exceeded 30 s$"):
            _run(factory, monotonic=lambda: next(ticks))
        assert _snapshot(factory) == before

    def test_error_mid_transaction_leaves_everything_unchanged(
        self,
        factory: sessionmaker[Session],
        demo_data: dict[str, int],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        def broken(db: Session, config: DemoConfig) -> Any:
            raise RuntimeError("database went away")

        monkeypatch.setattr(demo_reset, "apply_seed_plan", broken)
        before = _snapshot(factory)
        with pytest.raises(RuntimeError):
            _run(factory)
        assert _snapshot(factory) == before


class TestSeedResult:
    def test_startup_seeding_still_returns_every_seeded_id(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        ids = demo_seeding.seed_at_startup(DEMO, factory)
        assert len(ids) == 4 and demo_data["seeded"] in ids  # 003a RF-8: all of them


# ---------------------------------------------------------------------------
# The coordinator (RF-4 to RF-6, RF-9, RF-11, RF-12)
# ---------------------------------------------------------------------------

from datetime import timedelta  # noqa: E402

from sqlalchemy.exc import DBAPIError, OperationalError  # noqa: E402

from app.core.demo_settings import ResetConfig  # noqa: E402
from app.services.demo_reset import ResetCoordinator, failure_reason  # noqa: E402

CONFIG = ResetConfig(
    interval_hours=24,
    anchor_minutes=0,
    poll_seconds=60,
    retry_minutes=10,
    max_seconds=30,
    write_wait_seconds=5,
    max_waiting_writes=10,
)


class Clock:
    def __init__(self, now: datetime) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class FakeGate:
    def __init__(self, events: list[str], drained: bool = True) -> None:
        self.events = events
        self.drained = drained

    def close(self) -> None:
        self.events.append("close")

    def open(self) -> None:
        self.events.append("open")

    def drain(self, timeout: float) -> bool:
        self.events.append(f"drain {timeout:g}")
        return self.drained


class Harness:
    def __init__(
        self, factory: sessionmaker[Session], now: datetime, last: datetime | None
    ) -> None:
        self.factory = factory
        self.clock = Clock(now)
        self.events: list[str] = []
        self.gate = FakeGate(self.events)
        self.lock_ok = True
        self.on_lock_check: Callable[[], None] = lambda: None
        self.reconcile_error: Exception | None = None
        self.reconciled: list[list[int]] = []
        self.retries: list[datetime] = []
        self.coordinator = ResetCoordinator(
            demo=DEMO,
            config=CONFIG,
            session_factory=factory,
            gate=self.gate,
            clock=self.clock,
            lock_check=self._lock_check,
            reconcile=self._reconcile,
            schedule_retry=self.retries.append,
            last_slot=last,
        )
        self.coordinator.on_committed.append(lambda: self.events.append("committed"))

    def _lock_check(self) -> bool:
        self.on_lock_check()
        return self.lock_ok

    def _reconcile(self, first_check_ids: list[int]) -> None:
        self.events.append("reconcile")
        self.reconciled.append(list(first_check_ids))
        if self.reconcile_error is not None:
            raise self.reconcile_error


NOW = datetime(2026, 11, 28, 15, 0, tzinfo=UTC)
TODAY = datetime(2026, 11, 28, tzinfo=UTC)


def _harness(factory: sessionmaker[Session], last: datetime | None, now: datetime = NOW) -> Harness:
    return Harness(factory, now, last)


class TestDueChecks:
    def test_first_start_with_an_empty_slot_resets(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None)
        outcome = h.coordinator.check_due("startup")
        assert outcome.ran and outcome.ok
        assert h.coordinator.last_slot == TODAY and load_last_completed_slot(factory) == TODAY
        assert h.coordinator.state == "idle"

    def test_after_downtime_several_missed_slots_give_one_reset(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=TODAY - timedelta(days=3))
        assert h.coordinator.check_due("startup").ran
        assert h.events.count("close") == 1 and h.coordinator.last_slot == TODAY
        assert not h.coordinator.check_due("poll").ran  # nothing left to do

    @pytest.mark.parametrize("trigger", ["slot", "poll"])
    def test_a_new_slot_is_caught_by_the_slot_job_or_the_poll(
        self, factory: sessionmaker[Session], trigger: str
    ) -> None:
        h = _harness(factory, last=TODAY)
        assert not h.coordinator.check_due(trigger).ran  # type: ignore[arg-type]
        h.clock.now = TODAY + timedelta(days=1, seconds=30)
        assert h.coordinator.check_due(trigger).ran  # type: ignore[arg-type]
        assert h.coordinator.last_slot == TODAY + timedelta(days=1)

    def test_not_due_touches_nothing(self, factory: sessionmaker[Session]) -> None:
        h = _harness(factory, last=TODAY)
        assert not h.coordinator.check_due("poll").ran
        assert h.events == []

    def test_slot_is_fixed_when_the_reset_starts(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None, now=TODAY + timedelta(hours=23, minutes=59, seconds=59))

        def a_slot_passes() -> None:
            h.clock.now = TODAY + timedelta(days=1, seconds=5)

        h.on_lock_check = a_slot_passes
        h.coordinator.check_due("startup")
        assert h.coordinator.last_slot == TODAY  # the slot fixed at the start (N5)
        h.on_lock_check = lambda: None
        assert h.coordinator.check_due("poll").ran  # the newer slot: one more reset
        assert h.coordinator.last_slot == TODAY + timedelta(days=1)

    def test_nothing_starts_while_a_reset_runs(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None)
        nested: list[bool] = []

        def another_trigger() -> None:
            h.clock.now = NOW - timedelta(days=5)  # even a clock jump back waits its turn
            nested.append(h.coordinator.check_due("slot").ran)
            nested.append(h.coordinator.check_due("poll").ran)
            h.clock.now = NOW

        h.on_lock_check = another_trigger
        assert h.coordinator.check_due("startup").ran
        assert nested == [False, False] and h.events.count("close") == 1
        assert h.coordinator.state == "idle"


class TestSuccessAndFailure:
    def test_success_order_commit_reconcile_notify_open(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None)
        committed_before_reconcile: list[datetime | None] = []
        original = h._reconcile

        def reconcile(ids: list[int]) -> None:
            committed_before_reconcile.append(load_last_completed_slot(factory))
            original(ids)

        h.coordinator._reconcile = reconcile
        outcome = h.coordinator.check_due("poll")
        assert h.events == ["close", "drain 5", "reconcile", "committed", "open"]
        assert committed_before_reconcile == [TODAY]
        assert h.reconciled == [outcome.first_check_ids] and outcome.first_check_ids

    def test_failure_rolls_back_retries_reconciles_and_opens_without_notifying(
        self,
        factory: sessionmaker[Session],
        demo_data: dict[str, int],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        h = _harness(factory, last=TODAY - timedelta(days=1))
        h.lock_ok = False
        before = _snapshot(factory)
        outcome = h.coordinator.check_due("poll")
        assert outcome.ran and not outcome.ok
        assert _snapshot(factory) == before
        assert h.events == ["close", "drain 5", "reconcile", "open"]
        assert h.reconciled == [[]]
        assert h.coordinator.state == "retry_pending"
        assert h.coordinator.retry_at == NOW + timedelta(minutes=10) and h.retries == [
            h.coordinator.retry_at
        ]
        assert h.coordinator.last_slot == TODAY - timedelta(days=1)
        [error] = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
        assert "failed (demo lock not confirmed); retrying at 2026-11-28T15:10:00Z" in error

    def test_retry_pending_blocks_slot_and_poll_until_the_retry(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None)
        h.lock_ok = False
        h.coordinator.check_due("startup")
        h.lock_ok = True
        assert not h.coordinator.check_due("slot").ran
        assert not h.coordinator.check_due("poll").ran
        h.clock.now = NOW + timedelta(minutes=10)
        assert h.coordinator.check_due("retry").ok
        assert h.coordinator.state == "idle" and h.coordinator.retry_at is None

    def test_a_failing_retry_schedules_another(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None)
        h.lock_ok = False
        h.coordinator.check_due("startup")
        h.clock.now = NOW + timedelta(minutes=10)
        h.coordinator.check_due("retry")
        assert h.retries == [NOW + timedelta(minutes=10), NOW + timedelta(minutes=20)]

    @pytest.mark.parametrize("trigger", ["poll", "slot"])
    def test_a_missed_retry_job_is_taken_over_once_the_retry_time_has_passed(
        self, factory: sessionmaker[Session], demo_data: dict[str, int], trigger: str
    ) -> None:
        # The one-off retry job was discarded (it ran later than the misfire grace, e.g. a
        # paused machine): the next poll or slot after the retry time does the retry.
        h = _harness(factory, last=None)
        h.lock_ok = False
        h.coordinator.check_due("startup")
        h.lock_ok = True
        h.clock.now = NOW + timedelta(minutes=9, seconds=59)
        assert not h.coordinator.check_due(trigger).ran  # type: ignore[arg-type]
        h.clock.now = NOW + timedelta(minutes=15)
        assert h.coordinator.check_due(trigger).ok  # type: ignore[arg-type]
        assert h.coordinator.state == "idle" and h.coordinator.retry_at is None

    def test_a_skipped_retry_is_taken_over_by_the_next_poll(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        # The retry fired while another trigger held the turn, so its one-off job is used up.
        h = _harness(factory, last=None)
        h.lock_ok = False
        h.coordinator.check_due("startup")
        h.lock_ok = True
        h.clock.now = NOW + timedelta(minutes=10)
        with h.coordinator._turn:
            assert not h.coordinator.check_due("retry").ran
        h.clock.now = NOW + timedelta(minutes=10, seconds=60)
        assert h.coordinator.check_due("poll").ok

    def test_retry_delay_counts_from_when_the_failure_is_detected(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None)
        h.lock_ok = False

        def slow_attempt() -> None:
            h.clock.now = NOW + timedelta(seconds=30)  # the attempt took 30 s to fail

        h.on_lock_check = slow_attempt
        h.coordinator.check_due("startup")
        assert h.coordinator.retry_at == NOW + timedelta(seconds=30, minutes=10)
        assert h.retries == [NOW + timedelta(seconds=30, minutes=10)]

    def test_retry_when_no_longer_due_goes_idle(self, factory: sessionmaker[Session]) -> None:
        h = _harness(factory, last=None)
        h.lock_ok = False
        h.coordinator.check_due("startup")
        h.coordinator.last_slot = TODAY  # e.g. another path completed it
        assert not h.coordinator.check_due("retry").ran
        assert h.coordinator.state == "idle"

    def test_drain_timeout_fails_the_attempt_and_reopens_the_gate(
        self,
        factory: sessionmaker[Session],
        demo_data: dict[str, int],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        h = _harness(factory, last=None)
        h.gate.drained = False
        before = _snapshot(factory)
        assert not h.coordinator.check_due("startup").ok
        assert _snapshot(factory) == before and h.events[-1] == "open"
        assert any("writes still in progress after 5 s" in r.getMessage() for r in caplog.records)

    def test_reconciliation_failure_opens_the_gate_and_is_retried_by_the_poll(
        self,
        factory: sessionmaker[Session],
        demo_data: dict[str, int],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        h = _harness(factory, last=None)
        h.reconcile_error = RuntimeError("scheduler down")
        assert h.coordinator.check_due("poll").ok
        assert h.events[-1] == "open" and h.coordinator.reconcile_pending
        assert "Schedule reconciliation failed; retrying at every poll" in [
            r.getMessage() for r in caplog.records if r.levelname == "ERROR"
        ]
        h.reconcile_error = None
        assert not h.coordinator.check_due("poll").ran  # nothing due, but reconciliation retried
        assert not h.coordinator.reconcile_pending and h.reconciled[-1] == []

    def test_reconcile_false_at_startup(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None)
        outcome = h.coordinator.check_due("startup", reconcile=False)
        assert outcome.ok and "reconcile" not in h.events and outcome.first_check_ids

    def test_a_failing_notification_does_not_break_the_reset(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None)

        def broken() -> None:
            raise RuntimeError("boom")

        h.coordinator.on_committed.insert(0, broken)
        assert h.coordinator.check_due("poll").ok and h.events[-1] == "open"


class TestClockMovedBack:
    def test_later_slot_is_replaced_without_a_reset(
        self,
        factory: sessionmaker[Session],
        demo_data: dict[str, int],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        h = _harness(factory, last=TODAY + timedelta(days=2))
        before = _snapshot(factory)[:2]
        assert not h.coordinator.check_due("poll").ran
        assert h.coordinator.last_slot == TODAY and load_last_completed_slot(factory) == TODAY
        assert _snapshot(factory)[:2] == before and h.events == []
        assert any(
            r.levelname == "WARNING" and "later than now" in r.getMessage() for r in caplog.records
        )


class TestFailureReason:
    def test_reset_failed(self) -> None:
        assert failure_reason(ResetFailed("exceeded 30 s")) == "exceeded 30 s"

    def test_statement_timeout(self) -> None:
        class Canceled(Exception):
            pgcode = "57014"

        assert failure_reason(OperationalError("SELECT", {}, Canceled())) == "statement timeout"

    def test_stalled_transaction(self) -> None:
        error = DBAPIError("SELECT", {}, Exception("server closed the connection unexpectedly"))
        assert failure_reason(error) == "stalled in transaction"

    def test_other_errors_report_the_class(self) -> None:
        assert failure_reason(RuntimeError("x")) == "RuntimeError"
        assert failure_reason(DBAPIError("SELECT", {}, ValueError("x"))) == "ValueError"


class TestNotice:
    def test_each_state(self, factory: sessionmaker[Session], demo_data: dict[str, int]) -> None:
        h = _harness(factory, last=TODAY)
        assert h.coordinator.notice(NOW) == {
            "demo_notice": "Demo data resets every 24 hours.",
            "next_reset_at": "2026-11-29T00:00:00Z",
        }
        h.coordinator.last_slot = TODAY - timedelta(days=1)  # due
        assert h.coordinator.notice(NOW)["next_reset_at"] == "2026-11-28T15:00:00Z"
        h.lock_ok = False
        h.coordinator.check_due("poll")  # now retry pending
        assert h.coordinator.notice(NOW)["next_reset_at"] == "2026-11-28T15:10:00Z"
        h.coordinator.state = "running"
        assert h.coordinator.notice(NOW)["next_reset_at"] == "2026-11-28T15:00:00Z"


# ---------------------------------------------------------------------------
# Spec 003b RF-10: a committed reset clears attribution; a failed one doesn't
# ---------------------------------------------------------------------------

from app.services.demo_attribution import Attribution  # noqa: E402


class TestAttributionOnReset:
    def test_committed_reset_clears_attribution(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None)
        store = Attribution()
        store.record(demo_data["visitor_1"], "203.0.113.1")
        h.coordinator.on_committed.append(store.clear)
        assert h.coordinator.check_due("poll").ok
        assert store.owners() == {}

    def test_failed_reset_keeps_attribution(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        h = _harness(factory, last=None)
        h.lock_ok = False
        store = Attribution()
        store.record(demo_data["visitor_1"], "203.0.113.1")
        h.coordinator.on_committed.append(store.clear)
        assert not h.coordinator.check_due("poll").ok
        assert store.count("203.0.113.1") == 1


class TestRetentionBatchTurn:
    """Spec 005 RF-10, amending 003c RF-8: a reset waits for a cleanup batch in progress."""

    def test_reset_waits_for_a_batch_before_closing_the_gate(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        import threading

        from app.services import retention

        h = _harness(factory, last=None)
        assert retention.batch_turn.acquire(timeout=1)  # a batch is running
        outcome: list[Any] = []
        worker = threading.Thread(target=lambda: outcome.append(h.coordinator.check_due("poll")))
        try:
            worker.start()
            worker.join(0.3)
            assert worker.is_alive() and h.events == []  # nothing closed while waiting
            assert h.coordinator.state == "running"
        finally:
            retention.batch_turn.release()  # the batch ends
        worker.join(5)
        assert outcome and outcome[0].ok
        assert h.events == ["close", "drain 5", "reconcile", "committed", "open"]
        assert not retention.batch_turn.locked()  # released after the reset

    def test_the_reset_holds_the_turn_while_it_runs(
        self, factory: sessionmaker[Session], demo_data: dict[str, int]
    ) -> None:
        from app.services import retention

        h = _harness(factory, last=None)
        held: list[bool] = []
        h.on_lock_check = lambda: held.append(retention.batch_turn.locked())
        assert h.coordinator.check_due("poll").ok
        assert held == [True] and not retention.batch_turn.locked()


def test_the_turn_is_released_if_closing_the_gate_fails(
    factory: sessionmaker[Session], demo_data: dict[str, int]
) -> None:
    """Finding 6: taking the turn and closing the gate are inside the try."""
    from app.services import retention

    h = _harness(factory, last=None)

    def broken_close() -> None:
        raise RuntimeError("gate")

    h.gate.close = broken_close  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        h.coordinator.check_due("poll")
    assert not retention.batch_turn.locked()
