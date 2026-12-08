"""Demo-mode startup (spec 003a RF-4 to RF-9): seed validation, seeding, immediate first checks."""

import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest
from apscheduler.schedulers.background import BackgroundScheduler
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker
from sqlalchemy.pool import StaticPool

from app.core import config as config_module
from app.core import demo_settings, runtime
from app.core.demo_settings import DemoConfig, DemoConfigError, RateConfig, ResetConfig
from app.db.base import Base
from app.db.models.metrics import Metric
from app.db.models.services import Service
from app.services import demo_attribution, demo_gate, demo_reset, demo_seeding, rate_limiter
from app.services.demo_gate import WriteGate
from app.services.demo_reset import Outcome, ResetCoordinator
from app.services.demo_rules import SeedDefinition
from app.workers import scheduler as scheduler_module
from tests.conftest import FakeResolver


def _config(*seeds: SeedDefinition) -> DemoConfig:
    return DemoConfig(seeds=seeds, global_cap=20, per_host_cap=3, min_interval=300)


def _seed(url: str, name: str = "Seed", interval: int = 60) -> SeedDefinition:
    return SeedDefinition(name, url, 200, interval)


@pytest.fixture
def session_factory() -> Iterator[sessionmaker[Session]]:
    engine = create_engine(
        "sqlite:///:memory:", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(bind=engine)
    try:
        yield sessionmaker(bind=engine)
    finally:
        engine.dispose()


def _rows(factory: sessionmaker[Session]) -> list[tuple[str, str, int, bool]]:
    with factory() as db:
        return [
            (s.url, s.origin, s.check_interval, s.is_active)
            for s in db.query(Service).order_by(Service.id)
        ]


# ---------------------------------------------------------------------------
# RF-4: seed URLs and spec 002
# ---------------------------------------------------------------------------


class TestValidateSeedUrls:
    def test_public_and_unresolvable_hostnames_are_accepted(
        self, fake_resolver: FakeResolver
    ) -> None:
        fake_resolver.set("gone.example", error="name not found")
        demo_seeding.validate_seed_urls(
            _config(_seed("https://ok.example/"), _seed("https://gone.example/"))
        )

    def test_hostname_resolving_to_non_public_refuses(self, fake_resolver: FakeResolver) -> None:
        fake_resolver.set("internal.example", "10.0.0.5")
        config = _config(
            _seed("https://ok.example/"), _seed("https://internal.example/", name="Inside")
        )
        with pytest.raises(DemoConfigError) as exc:
            demo_seeding.validate_seed_urls(config)
        assert exc.value.errors == [
            "DEMO_SEED_SERVICES: definition #2 (Inside): url resolves to a non-public address"
        ]
        assert "10.0.0.5" not in str(exc.value)

    def test_hostnames_are_resolved_concurrently(self, fake_resolver: FakeResolver) -> None:
        fake_resolver.delay = 0.5
        config = _config(*[_seed(f"https://h{i}.example/") for i in range(4)])
        started = time.monotonic()
        demo_seeding.validate_seed_urls(config)
        assert time.monotonic() - started < 1.5  # sequential would take about 2 s


# ---------------------------------------------------------------------------
# RF-5, RF-6, RF-7, RF-9: seeding at startup
# ---------------------------------------------------------------------------


class TestSeedAtStartup:
    def test_seeds_are_created(self, session_factory: sessionmaker[Session]) -> None:
        ids = demo_seeding.seed_at_startup(_config(_seed("https://a.example/")), session_factory)
        assert _rows(session_factory) == [("https://a.example/", "seeded", 60, True)]
        assert len(ids) == 1

    def test_restart_creates_no_duplicate_and_keeps_checks(
        self, session_factory: sessionmaker[Session]
    ) -> None:
        config = _config(_seed("https://a.example/"))
        [first_id] = demo_seeding.seed_at_startup(config, session_factory)
        with session_factory() as db:
            db.add(Metric(service_id=first_id, status="UP", status_code=200, response_time_ms=10.0))
            db.commit()
        assert demo_seeding.seed_at_startup(config, session_factory) == [first_id]
        with session_factory() as db:
            assert db.query(Service).count() == 1 and db.query(Metric).count() == 1

    def test_adopts_corrects_reactivates_and_demotes(
        self, session_factory: sessionmaker[Session]
    ) -> None:
        with session_factory() as db:
            db.add_all(
                [
                    Service(
                        name="v",
                        url="https://A.example",
                        check_interval=999,
                        is_active=False,
                        origin="visitor",
                    ),
                    Service(name="old", url="https://old.example/", origin="seeded"),
                    Service(name="o", url="https://ordinary.example/", origin="ordinary"),
                ]
            )
            db.commit()
        demo_seeding.seed_at_startup(
            _config(_seed("https://a.example/", interval=120)), session_factory
        )
        assert _rows(session_factory) == [
            ("https://A.example", "seeded", 120, True),
            ("https://old.example/", "ordinary", 60, True),
            ("https://ordinary.example/", "ordinary", 60, True),
        ]

    def test_failure_refuses_startup_and_commits_nothing(
        self, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*args: Any, **kwargs: Any) -> None:
            raise RuntimeError("database unavailable")

        real_apply = demo_seeding.apply_seed_plan

        def apply_then_fail(db: Session, config: DemoConfig) -> demo_seeding.SeedResult:
            result = real_apply(db, config)
            boom()
            return result

        monkeypatch.setattr(demo_seeding, "apply_seed_plan", apply_then_fail)
        with pytest.raises(RuntimeError):
            demo_seeding.seed_at_startup(_config(_seed("https://a.example/")), session_factory)
        assert _rows(session_factory) == []


# ---------------------------------------------------------------------------
# RF-8: immediate first checks, exempt from the lateness cutoff (real scheduler)
# ---------------------------------------------------------------------------


class TestFirstChecks:
    def test_twenty_slow_first_checks_with_ten_workers_none_skipped(
        self, session_factory: sessionmaker[Session], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        ids = demo_seeding.seed_at_startup(
            _config(*[_seed(f"https://s{i}.example/", interval=3600) for i in range(20)]),
            session_factory,
        )
        done: list[int] = []
        lock = threading.Lock()

        def slow_check(service_id: int) -> None:
            time.sleep(1.2)  # longer than the default 1 s misfire grace
            with lock:
                done.append(service_id)

        real = BackgroundScheduler()  # default: 10 worker threads, misfire grace 1 s
        monkeypatch.setattr(scheduler_module, "scheduler", real)
        monkeypatch.setattr(scheduler_module, "SessionLocal", session_factory)
        monkeypatch.setattr(scheduler_module, "check_service_by_id", slow_check)
        try:
            scheduler_module.start_scheduler(first_check_ids=ids)
            interval_job = real.get_job(f"service_{ids[0]}")
            assert interval_job is not None and interval_job.misfire_grace_time == 1
            deadline = time.monotonic() + 10
            while len(done) < 20 and time.monotonic() < deadline:
                time.sleep(0.1)
        finally:
            real.shutdown(wait=False)
        assert sorted(done) == sorted(ids)

    def test_first_check_job_has_no_lateness_cutoff(self, monkeypatch: pytest.MonkeyPatch) -> None:
        real = BackgroundScheduler()
        monkeypatch.setattr(scheduler_module, "scheduler", real)
        scheduler_module.schedule_first_check(42)
        job = real.get_job("first_check_42")
        assert job is not None and job.misfire_grace_time is None


# ---------------------------------------------------------------------------
# Startup wiring (lifespan)
# ---------------------------------------------------------------------------


NOW = datetime(2026, 11, 28, 15, 0, 0, 500000, tzinfo=UTC)
RESET_CONFIG = ResetConfig(24, 0, 60, 10, 30, 5, 10)
RATE_CONFIG = RateConfig(60, 60, 10, 60, 3, 0, 100, 64, 10000)
STARTUP_RESET_OK = Outcome(ran=True, ok=True, first_check_ids=[9, 11])


class FakeCoordinator:
    """Records how the lifespan uses the coordinator (spec 003c RF-2)."""

    def __init__(self, steps: list[str], outcome: Outcome, **kwargs: Any) -> None:
        self.steps = steps
        self.outcome = outcome
        self.kwargs = kwargs
        self.on_committed: list[Callable[[], None]] = []
        steps.append("coordinator")

    def check_due(self, trigger: str, reconcile: bool = True) -> Outcome:
        self.steps.append(f"check_due {trigger} reconcile={reconcile}")
        return self.outcome

    def notice(self, now: datetime) -> dict[str, str]:
        return {"demo_notice": "x", "next_reset_at": "y"}


class TestLifespan:
    def _run(
        self,
        monkeypatch: pytest.MonkeyPatch,
        seed_result: Callable[..., list[int]],
        outcome: Outcome = STARTUP_RESET_OK,
    ) -> tuple[list[str], dict[str, Any]]:
        from app import main

        steps: list[str] = []
        started: dict[str, Any] = {}

        def seed(config: DemoConfig) -> list[int]:
            steps.append("seed")
            return seed_result(config)

        def start_scheduler(**kw: Any) -> None:
            steps.append("start_scheduler")
            started.update(kw)

        monkeypatch.setattr(runtime, "_started_by_serve", True)  # spec 003d RF-2
        monkeypatch.setattr(config_module.settings, "DEMO_MODE", "true")
        monkeypatch.setattr(main, "load_demo_config", lambda: _config(_seed("https://a.example/")))
        monkeypatch.setattr(main, "load_reset_config", lambda: RESET_CONFIG)
        monkeypatch.setattr(main, "load_last_completed_slot", lambda factory: None)
        monkeypatch.setattr(main, "validate_seed_urls", lambda config: steps.append("validate"))
        monkeypatch.setattr(main, "seed_at_startup", seed)
        monkeypatch.setattr(
            main, "ResetCoordinator", lambda **kw: FakeCoordinator(steps, outcome, **kw)
        )
        monkeypatch.setattr(main, "start_scheduler", start_scheduler)
        monkeypatch.setattr(main, "start_demo_jobs", lambda c: steps.append("start_demo_jobs"))
        monkeypatch.setattr(main, "load_rate_config", lambda global_cap: RATE_CONFIG)
        monkeypatch.setattr(
            main, "add_sweep_job", lambda sweep, seconds: steps.append(f"add_sweep_job {seconds}")
        )
        monkeypatch.setattr(rate_limiter, "limiter", None)
        monkeypatch.setattr(demo_attribution, "attribution", None)
        monkeypatch.setattr(demo_settings, "rate_config", None)
        monkeypatch.setattr(main, "stop_demo_jobs", lambda: steps.append("stop_demo_jobs"))
        monkeypatch.setattr(main, "stop_scheduler", lambda: steps.append("stop_scheduler"))
        monkeypatch.setattr(runtime, "wrap_stop_signals", lambda: steps.append("wrap_signals"))
        monkeypatch.setattr(main, "start_cleanup_worker", lambda: steps.append("start_cleanup"))
        monkeypatch.setattr(main, "stop_cleanup_worker", lambda: steps.append("stop_cleanup"))
        monkeypatch.setattr(demo_settings, "demo_config", None)
        monkeypatch.setattr(demo_reset, "coordinator", None)
        monkeypatch.setattr(demo_gate, "gate", None)
        with TestClient(main.app):
            assert demo_settings.demo_config is not None
            assert demo_reset.coordinator is not None and demo_gate.gate is not None
            # Spec 003b: limiter and attribution published; a committed reset clears attribution.
            assert rate_limiter.limiter is not None and rate_limiter.limiter.config == RATE_CONFIG
            store = demo_attribution.attribution
            assert store is not None and demo_settings.rate_config == RATE_CONFIG
            assert demo_reset.coordinator.on_committed == [store.clear]
        assert demo_reset.coordinator is None and demo_gate.gate is None  # cleared at shutdown
        assert rate_limiter.limiter is None and demo_attribution.attribution is None
        assert demo_settings.rate_config is None
        return steps, started

    def test_startup_order(self, monkeypatch: pytest.MonkeyPatch) -> None:
        steps, started = self._run(monkeypatch, lambda config: [7, 9])
        assert steps == [
            "validate",
            "seed",
            "coordinator",
            "check_due startup reconcile=False",
            "start_scheduler",
            "start_demo_jobs",
            "add_sweep_job 60",
            "wrap_signals",
            "start_cleanup",  # spec 005 RF-3: the last start-up step
            "stop_cleanup",  # spec 005 RF-12: the first shutdown step
            "stop_demo_jobs",
            "stop_scheduler",
        ]
        # Seeded ids (003a RF-8) plus the seeds the startup reset created or adopted.
        assert started == {"first_check_ids": [7, 9, 11]}

    def test_a_failed_startup_reset_still_starts(self, monkeypatch: pytest.MonkeyPatch) -> None:
        steps, started = self._run(monkeypatch, lambda config: [7], Outcome(ran=True, ok=False))
        assert "start_demo_jobs" in steps and started == {"first_check_ids": [7]}

    def test_seeding_failure_refuses_startup(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def fail(config: DemoConfig) -> list[int]:
            raise RuntimeError("seeding failed")

        with pytest.raises(RuntimeError, match="seeding failed"):
            self._run(monkeypatch, fail)

    def test_demo_mode_off_starts_no_demo_machinery(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app import main

        steps: list[str] = []
        monkeypatch.setattr(config_module.settings, "DEMO_MODE", "false")
        monkeypatch.setattr(main, "start_scheduler", lambda **kw: steps.append("start_scheduler"))
        monkeypatch.setattr(main, "start_demo_jobs", lambda c: steps.append("start_demo_jobs"))
        monkeypatch.setattr(main, "stop_demo_jobs", lambda: steps.append("stop_demo_jobs"))
        monkeypatch.setattr(main, "stop_scheduler", lambda: steps.append("stop_scheduler"))
        monkeypatch.setattr(runtime, "wrap_stop_signals", lambda: steps.append("wrap_signals"))
        monkeypatch.setattr(main, "start_cleanup_worker", lambda: steps.append("start_cleanup"))
        monkeypatch.setattr(main, "stop_cleanup_worker", lambda: steps.append("stop_cleanup"))
        with TestClient(main.app) as client:
            assert demo_reset.coordinator is None and demo_gate.gate is None
            assert rate_limiter.limiter is None and demo_attribution.attribution is None
            assert set(client.get("/").json()) == {"name", "version", "docs"}
        # Spec 005: the stop signal is chained and the cleanup worker runs in this mode too.
        assert steps == [
            "start_scheduler",
            "wrap_signals",
            "start_cleanup",
            "stop_cleanup",
            "stop_demo_jobs",
            "stop_scheduler",
        ]


def test_seeding_before_the_catch_up_reset_keeps_an_adopted_visitor_history(
    session_factory: sessionmaker[Session],
) -> None:
    """RF-2: a visitor service on a seed URL is adopted at seeding, so the reset keeps it."""
    with session_factory() as db:
        visitor = Service(name="v", url="https://a.example/", origin="visitor")
        db.add(visitor)
        db.flush()
        db.add(Metric(service_id=visitor.id, status="UP", status_code=200, response_time_ms=1.0))
        db.commit()
        visitor_id = visitor.id
    config = _config(_seed("https://a.example/"))
    demo_seeding.seed_at_startup(config, session_factory)
    coordinator = ResetCoordinator(
        demo=config,
        config=RESET_CONFIG,
        session_factory=session_factory,
        gate=WriteGate(5, 10),
        lock_check=lambda: True,
        reconcile=lambda ids: None,
    )
    assert coordinator.check_due("startup", reconcile=False).ok
    with session_factory() as db:
        assert db.query(Metric).filter(Metric.service_id == visitor_id).count() == 1
        kept = db.get(Service, visitor_id)
        assert kept is not None and kept.origin == "seeded"


class TestRootNotice:
    """Spec 003c RF-12: `GET /` reads the notice from memory, never from the database."""

    def _coordinator(self, last: datetime | None) -> ResetCoordinator:
        def no_database() -> Any:
            raise AssertionError("GET / must not query the database")

        return ResetCoordinator(
            demo=_config(_seed("https://a.example/")),
            config=RESET_CONFIG,
            session_factory=no_database,  # type: ignore[arg-type]
            gate=WriteGate(5, 10),
            clock=lambda: NOW,
            last_slot=last,
        )

    def _root(
        self,
        monkeypatch: pytest.MonkeyPatch,
        coordinator: ResetCoordinator | None,
        demo: str = "true",
    ) -> dict[str, Any]:
        from app import main

        monkeypatch.setattr(config_module.settings, "DEMO_MODE", demo)
        monkeypatch.setattr(demo_reset, "coordinator", coordinator)
        monkeypatch.setattr(main, "utc_now", lambda: NOW)
        return main.root_info()  # spec 006: the JSON part of GET /

    def test_idle(self, monkeypatch: pytest.MonkeyPatch) -> None:
        body = self._root(monkeypatch, self._coordinator(datetime(2026, 11, 28, tzinfo=UTC)))
        assert body == {
            "name": "Service Monitoring API",
            "version": "1.0.0",
            "docs": "/docs",
            "demo_notice": "Demo data resets every 24 hours.",
            "next_reset_at": "2026-11-29T00:00:00Z",
        }

    def test_due(self, monkeypatch: pytest.MonkeyPatch) -> None:
        body = self._root(monkeypatch, self._coordinator(None))
        assert body["next_reset_at"] == "2026-11-28T15:00:01Z"  # now, rounded up

    def test_running(self, monkeypatch: pytest.MonkeyPatch) -> None:
        coordinator = self._coordinator(datetime(2026, 11, 28, tzinfo=UTC))
        coordinator.state = "running"
        assert self._root(monkeypatch, coordinator)["next_reset_at"] == "2026-11-28T15:00:01Z"

    def test_retry_pending(self, monkeypatch: pytest.MonkeyPatch) -> None:
        coordinator = self._coordinator(None)
        coordinator.state = "retry_pending"
        coordinator.retry_at = datetime(2026, 11, 28, 15, 10, tzinfo=UTC)
        assert self._root(monkeypatch, coordinator)["next_reset_at"] == "2026-11-28T15:10:00Z"

    def test_absent_with_demo_mode_off(self, monkeypatch: pytest.MonkeyPatch) -> None:
        body = self._root(monkeypatch, None, demo="false")
        assert body == {"name": "Service Monitoring API", "version": "1.0.0", "docs": "/docs"}


# ---------------------------------------------------------------------------
# Spec 003d RF-2, RF-7a, RF-8: start marker and lock status
# ---------------------------------------------------------------------------


class TestStartMarker:
    def test_demo_mode_without_the_marker_refuses_before_any_demo_step(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from app import main

        monkeypatch.setattr(runtime, "_started_by_serve", False)
        monkeypatch.setattr(config_module.settings, "DEMO_MODE", "true")
        loaded: list[bool] = []
        monkeypatch.setattr(main, "load_demo_config", lambda: loaded.append(True))
        monkeypatch.setattr(main, "start_scheduler", lambda **kw: None)
        monkeypatch.setattr(main, "stop_scheduler", lambda: None)
        with pytest.raises(RuntimeError) as exc:
            with TestClient(main.app):
                pass
        assert str(exc.value) == (
            "Demo mode must be started with the project start command (python -m app.serve)"
        )
        assert loaded == []

    def test_demo_mode_off_ignores_the_marker(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from app import main

        monkeypatch.setattr(runtime, "_started_by_serve", False)
        monkeypatch.setattr(config_module.settings, "DEMO_MODE", "false")
        started: list[bool] = []
        monkeypatch.setattr(main, "start_scheduler", lambda **kw: started.append(True))
        monkeypatch.setattr(main, "stop_scheduler", lambda: None)
        with TestClient(main.app):
            pass
        assert started == [True]

    def test_mark_started_by_serve(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(runtime, "_started_by_serve", False)
        assert runtime.started_by_serve() is False
        runtime.mark_started_by_serve()
        assert runtime.started_by_serve() is True


class TestLockStatus:
    def test_no_lock_is_not_held(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(runtime, "_demo_lock", None)
        assert runtime.demo_lock_is_held() is False

    @pytest.mark.parametrize("held", [True, False])
    def test_asks_the_lock(self, monkeypatch: pytest.MonkeyPatch, held: bool) -> None:
        class FakeLock:
            def is_held(self) -> bool:
                return held

        monkeypatch.setattr(runtime, "_demo_lock", None)
        runtime.set_demo_lock(FakeLock())
        assert runtime.demo_lock_is_held() is held
