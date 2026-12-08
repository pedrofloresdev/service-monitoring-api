import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse

from app.api.v1 import PREFIX as V1_PREFIX
from app.api.v1 import metrics, services, status
from app.core import demo_settings, runtime
from app.core.config import settings
from app.core.demo_settings import load_demo_config, load_rate_config, load_reset_config
from app.db.session import SessionLocal
from app.services import demo_attribution, demo_gate, demo_reset, rate_limiter, rate_middleware
from app.services.demo_attribution import Attribution
from app.services.demo_gate import DemoWriteGateMiddleware, WriteGate
from app.services.demo_reset import ResetCoordinator, load_last_completed_slot
from app.services.demo_seeding import seed_at_startup, validate_seed_urls
from app.services.negotiation import prefers_html
from app.services.rate_limiter import RateLimiter
from app.services.rate_middleware import RateLimitMiddleware
from app.services.url_safety import UnsafeDestinationError
from app.workers.demo_jobs import add_sweep_job, start_demo_jobs, stop_demo_jobs
from app.workers.retention_worker import start_cleanup_worker, stop_cleanup_worker
from app.workers.scheduler import start_scheduler, stop_scheduler

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    # Any exception here fails the lifespan startup, so the server refuses to start.
    if settings.demo_mode:
        if not runtime.started_by_serve():  # spec 003d RF-2, before any demo step
            raise RuntimeError(runtime.START_COMMAND_MESSAGE)
        config = load_demo_config()  # every invalid setting at once (spec 003a RF-3)
        reset_config = load_reset_config()  # spec 003c RF-1
        validate_seed_urls(config)  # RF-4
        seeded_ids = seed_at_startup(config)  # one transaction (RF-5 to RF-7)
        demo_settings.demo_config = config
        gate = demo_gate.gate = WriteGate(
            reset_config.write_wait_seconds, reset_config.max_waiting_writes
        )
        coordinator = demo_reset.coordinator = ResetCoordinator(
            demo=config,
            config=reset_config,
            session_factory=SessionLocal,
            gate=gate,
            last_slot=load_last_completed_slot(SessionLocal),
        )
        # Spec 003c RF-2: a due reset before the scheduler starts; a failure only schedules a
        # retry. Starting the scheduler is the reconciliation, so the reset doesn't reconcile.
        outcome = coordinator.check_due("startup", reconcile=False)
        start_scheduler(first_check_ids=sorted(set(seeded_ids) | set(outcome.first_check_ids)))
        start_demo_jobs(coordinator)
        # Spec 003b: rate limits and the per-client cap, in memory, for this process only.
        rate = demo_settings.rate_config = load_rate_config(config.global_cap)
        limiter = rate_limiter.limiter = RateLimiter(rate)
        store = demo_attribution.attribution = Attribution()
        coordinator.on_committed.append(store.clear)  # a committed reset clears attribution
        add_sweep_job(lambda: limiter.sweep(rate_middleware.clock()), rate.general_window)
        runtime.wrap_stop_signals()  # RF-13
    else:
        start_scheduler()
        runtime.wrap_stop_signals()  # spec 005 RF-12: the cleanup stops at the stop signal
    start_cleanup_worker()  # spec 005 RF-3: last, in the background; serving doesn't wait
    yield
    stop_cleanup_worker()  # spec 005 RF-12: no further batch
    stop_demo_jobs()
    stop_scheduler()
    demo_reset.coordinator = None
    demo_gate.gate = None
    rate_limiter.limiter = None
    demo_attribution.attribution = None
    demo_settings.rate_config = None


app = FastAPI(
    title="Service Monitoring API",
    description="Monitor external and internal services, track uptime, and get real-time observability.",
    version="1.0.0",
    lifespan=lifespan,
)


@app.exception_handler(UnsafeDestinationError)
async def unsafe_destination_handler(request: Request, exc: UnsafeDestinationError) -> JSONResponse:
    """Same shape as FastAPI request-validation errors (spec 002 RF-5)."""
    error = {"type": "url_not_allowed", "loc": ["body", "url"], "msg": str(exc)}
    return JSONResponse(
        status_code=422, content={"detail": [{**error, "input": exc.submitted_url}]}
    )


# Spec 003c RF-7: holds writes during a demo reset; passes everything through otherwise.
app.add_middleware(DemoWriteGateMiddleware)
# Spec 003b RF-7: added last, so it is outermost and a 429 comes before everything else.
app.add_middleware(RateLimitMiddleware)

app.include_router(services.router, prefix=V1_PREFIX)
app.include_router(metrics.router, prefix=V1_PREFIX)
app.include_router(status.router, prefix=V1_PREFIX)


# response_model=None keeps the OpenAPI schema unchanged: without it FastAPI would
# derive a response model from the return annotation.
DOCS_PATH = "/docs"  # FastAPI's default docs_url; the JSON and the redirect share it


# Spec 006: browsers go to the docs, everyone else gets the JSON. No docstring here: FastAPI
# would publish it as the operation's description and change the API schema document.
@app.get("/", tags=["root"], response_model=None)
def root(request: Request, response: Response) -> dict[str, str] | RedirectResponse:
    if prefers_html(request.headers.getlist("accept")):
        return RedirectResponse(DOCS_PATH, status_code=307, headers={"Vary": "Accept"})
    response.headers["Vary"] = "Accept"
    return root_info()


def root_info() -> dict[str, str]:
    info = {"name": "Service Monitoring API", "version": "1.0.0", "docs": DOCS_PATH}
    coordinator = demo_reset.coordinator
    if settings.demo_mode and coordinator is not None:  # spec 003c RF-12, from memory only
        info.update(coordinator.notice(utc_now()))
    return info


def utc_now() -> datetime:
    return datetime.now(UTC)


@app.get("/health", tags=["root"], response_model=None)
def health() -> dict[str, str]:
    return {"status": "ok"}
