"""The demo jobs: slot, poll and retry, in their own scheduler (spec 003c RF-6; plan §7.6).

They are separate from the check jobs, so busy check workers never delay or skip them. A run
up to one poll interval late still runs, and several late runs of a job collapse into one.
003d's lock-loss handling and the application shutdown stop them.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from apscheduler.executors.pool import ThreadPoolExecutor
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.date import DateTrigger
from apscheduler.triggers.interval import IntervalTrigger

from app.services.demo_reset_rules import next_slot

if TYPE_CHECKING:
    from app.services.demo_reset import ResetCoordinator

logger = logging.getLogger(__name__)

SLOT_JOB = "demo_reset_slot"
POLL_JOB = "demo_reset_poll"
RETRY_JOB = "demo_reset_retry"

demo_scheduler: BackgroundScheduler | None = None


def start_demo_jobs(
    coordinator: ResetCoordinator, *, now: datetime | None = None
) -> BackgroundScheduler:
    global demo_scheduler
    config = coordinator.config
    scheduler = BackgroundScheduler(
        executors={"default": ThreadPoolExecutor(2)},
        job_defaults={
            "misfire_grace_time": config.poll_seconds,
            "coalesce": True,
            "max_instances": 1,
        },
        timezone=UTC,
    )
    first_slot = next_slot(now or datetime.now(UTC), config.anchor_minutes, config.interval_hours)
    scheduler.add_job(
        coordinator.check_due,
        IntervalTrigger(hours=config.interval_hours, start_date=first_slot, timezone=UTC),
        args=["slot"],
        id=SLOT_JOB,
    )
    scheduler.add_job(
        coordinator.check_due,
        IntervalTrigger(seconds=config.poll_seconds, timezone=UTC),
        args=["poll"],
        id=POLL_JOB,
    )

    def schedule_retry(at: datetime) -> None:
        scheduler.add_job(
            coordinator.check_due,
            DateTrigger(run_date=at, timezone=UTC),
            args=["retry"],
            id=RETRY_JOB,
            replace_existing=True,
        )

    coordinator.schedule_retry = schedule_retry
    if coordinator.retry_at is not None:  # a startup reset failed
        schedule_retry(coordinator.retry_at)
    scheduler.start()
    demo_scheduler = scheduler
    logger.info("Demo jobs started; next reset slot %s", first_slot.isoformat())
    return scheduler


def stop_demo_jobs() -> None:
    global demo_scheduler
    if demo_scheduler is not None and demo_scheduler.running:
        demo_scheduler.shutdown(wait=False)  # never waits for a running reset (RF-13)
        logger.info("Demo jobs stopped")
    demo_scheduler = None


SWEEP_JOB = "demo_rate_sweep"


def add_sweep_job(sweep: Callable[[], object], seconds: int) -> None:
    """Spec 003b RF-11: drop idle rate-limit counters every general window.

    A failing sweep is logged and never affects requests.
    """
    if demo_scheduler is None:
        return

    def run() -> None:
        try:
            sweep()
        except Exception:
            logger.exception("Rate limiter sweep failed")

    demo_scheduler.add_job(
        run,
        IntervalTrigger(seconds=seconds, timezone=UTC),
        id=SWEEP_JOB,
        replace_existing=True,
    )
