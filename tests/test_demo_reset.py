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
