"""Spec 003a RNF-3: caps and duplicate detection hold under concurrent writes on PostgreSQL.

Each thread uses its own session, as concurrent requests do. A barrier releases all of
them at once so they race through the checks and the commit.
"""

import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

from app.core.demo_settings import DemoConfig
from app.db.models.services import Service, ServiceOrigin
from app.schemas.services import ServiceCreate, ServiceUpdate
from app.services import service_writes
from app.services.demo_rules import cap_host
from tests.postgres.conftest import AlembicRunner

pytestmark = pytest.mark.postgres

THREADS = 8
# Delay after each cap and duplicate check, so every thread passes its checks before any
# commits: without the lock the caps would be exceeded, and without the commit-time
# duplicate handling the races would be errors instead of 409. With the lock, the cap
# re-checks run one at a time.
CHECK_DELAY_SECONDS = 0.2
Outcome = str  # "ok", or the name of the domain exception raised


@pytest.fixture
def factory(
    make_database: Callable[[], str], alembic: AlembicRunner
) -> Iterator[sessionmaker[Session]]:
    url = make_database()
    result = alembic(url, "upgrade", "head")
    assert result.returncode == 0, result.output
    engine = create_engine(url, pool_size=THREADS, max_overflow=THREADS)
    try:
        yield sessionmaker(bind=engine)
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def slow_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("_check_global_cap", "_check_client_cap", "_check_host_cap", "duplicate_exists"):
        real = getattr(service_writes, name)

        def slowed(*args: Any, _real: Any = real, **kwargs: Any) -> Any:
            result = _real(*args, **kwargs)
            time.sleep(CHECK_DELAY_SECONDS)
            return result

        monkeypatch.setattr(service_writes, name, slowed)


def _insert(factory: sessionmaker[Session], *urls: str, origin: str = "visitor") -> list[int]:
    with factory() as db:
        services = [Service(name=f"s{i}", url=u, origin=origin) for i, u in enumerate(urls)]
        db.add_all(services)
        db.commit()
        return [s.id for s in services]


def _race(factory: sessionmaker[Session], work: list[Callable[[Session], object]]) -> list[Outcome]:
    barrier = threading.Barrier(len(work))
    outcomes: list[Outcome] = [""] * len(work)

    def run(index: int) -> None:
        with factory() as db:
            barrier.wait()
            try:
                work[index](db)
                outcomes[index] = "ok"
            except Exception as exc:  # anything unexpected is reported by name, never hidden
                outcomes[index] = type(exc).__name__

    threads = [threading.Thread(target=run, args=(i,)) for i in range(len(work))]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    return outcomes


def _visitor_urls(factory: sessionmaker[Session]) -> list[str]:
    with factory() as db:
        return [
            url
            for (url,) in db.query(Service.url).filter(
                Service.origin == ServiceOrigin.VISITOR.value
            )
        ]


def _create(url: str) -> Callable[[Session], object]:
    return lambda db: service_writes.create_service(
        db, ServiceCreate(name="n", url=url, check_interval=300)
    )


def _update(service_id: int, url: str) -> Callable[[Session], object]:
    return lambda db: service_writes.update_service(db, service_id, ServiceUpdate(url=url))


def test_concurrent_creates_at_global_cap_never_exceed_it(
    factory: sessionmaker[Session], demo_config: DemoConfig
) -> None:
    _insert(factory, *[f"https://pre{i}.example/" for i in range(demo_config.global_cap - 1)])
    outcomes = _race(factory, [_create(f"https://new{i}.example/") for i in range(THREADS)])
    assert sorted(outcomes) == ["DemoCapReached"] * (THREADS - 1) + ["ok"]
    assert len(_visitor_urls(factory)) == demo_config.global_cap


def test_concurrent_creates_at_per_host_cap_never_exceed_it(
    factory: sessionmaker[Session], demo_config: DemoConfig
) -> None:
    _insert(factory, *[f"https://h.example/pre{i}" for i in range(demo_config.per_host_cap - 1)])
    outcomes = _race(factory, [_create(f"https://h.example/new{i}") for i in range(THREADS)])
    assert sorted(outcomes) == ["DemoCapReached"] * (THREADS - 1) + ["ok"]
    hosts = [cap_host(u) for u in _visitor_urls(factory)]
    assert hosts.count("h.example") == demo_config.per_host_cap


def test_concurrent_host_changing_updates_never_exceed_per_host_cap(
    factory: sessionmaker[Session], demo_config: DemoConfig
) -> None:
    _insert(factory, *[f"https://t.example/pre{i}" for i in range(demo_config.per_host_cap - 1)])
    ids = _insert(factory, *[f"https://other{i}.example/" for i in range(THREADS)])
    outcomes = _race(factory, [_update(i, f"https://t.example/moved{i}") for i in ids])
    assert sorted(outcomes) == ["DemoCapReached"] * (THREADS - 1) + ["ok"]
    hosts = [cap_host(u) for u in _visitor_urls(factory)]
    assert hosts.count("t.example") == demo_config.per_host_cap


@pytest.mark.parametrize("demo", [False, True], ids=["demo-off", "demo-on"])
def test_concurrent_duplicate_creates_give_409_never_500(
    factory: sessionmaker[Session], request: pytest.FixtureRequest, demo: bool
) -> None:
    if demo:
        request.getfixturevalue("demo_config")
    outcomes = _race(factory, [_create("https://same.example/") for _ in range(THREADS)])
    assert sorted(outcomes) == ["DuplicateUrl"] * (THREADS - 1) + ["ok"]


@pytest.mark.parametrize("demo", [False, True], ids=["demo-off", "demo-on"])
def test_concurrent_duplicate_updates_give_409_never_500(
    factory: sessionmaker[Session], request: pytest.FixtureRequest, demo: bool
) -> None:
    if demo:
        request.getfixturevalue("demo_config")
    ids = _insert(factory, *[f"https://u{i}.example/" for i in range(THREADS)])
    outcomes = _race(factory, [_update(i, "https://same.example/") for i in ids])
    assert sorted(outcomes) == ["DuplicateUrl"] * (THREADS - 1) + ["ok"]


# ---------------------------------------------------------------------------
# Spec 003b RF-9, RNF-3: the per-client cap under concurrency
# ---------------------------------------------------------------------------


def test_concurrent_creates_from_one_client_never_exceed_the_per_client_cap(
    factory: sessionmaker[Session], demo_config: DemoConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.core import demo_settings
    from app.core.demo_settings import RateConfig
    from app.services import demo_attribution
    from app.services.demo_attribution import Attribution

    store = Attribution()
    real_record = store.record

    def slow_record(service_id: int, client: str) -> None:
        # The advisory lock is released at the commit, before the attribution is recorded;
        # only the process lock keeps another create from re-checking in that window.
        time.sleep(CHECK_DELAY_SECONDS)
        real_record(service_id, client)

    store.record = slow_record  # type: ignore[method-assign]
    monkeypatch.setattr(demo_attribution, "attribution", store)
    monkeypatch.setattr(
        demo_settings, "rate_config", RateConfig(60, 60, 10, 60, 1, 0, 100, 64, 10000)
    )

    def create_as_a(index: int) -> Callable[[Session], object]:
        payload = ServiceCreate(name="n", url=f"https://c{index}.example/", check_interval=300)
        return lambda db: service_writes.create_service(db, payload, client="A")

    work = [create_as_a(i) for i in range(THREADS)]
    outcomes = _race(factory, work)
    assert sorted(outcomes) == ["DemoCapReached"] * (THREADS - 1) + ["ok"]
    assert store.count("A") == 1
    assert len(_visitor_urls(factory)) == 1
