import logging
import threading
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

from apscheduler.schedulers.background import BackgroundScheduler

from app.db.models.services import Service
from app.db.session import SessionLocal
from app.services.monitor import check_service_by_id

logger = logging.getLogger(__name__)

scheduler = BackgroundScheduler()

# Spec 003c RF-5: request schedule changes and reconciliation take turns, one at a time.
schedule_lock = threading.RLock()

_JOB_PREFIX = "service_"


def _job_id(service_id: int) -> str:
    return f"{_JOB_PREFIX}{service_id}"


def _add_interval_job(service_id: int, interval: int) -> None:
    scheduler.add_job(
        check_service_by_id,
        trigger="interval",
        seconds=interval,
        id=_job_id(service_id),
        args=[service_id],
        replace_existing=True,
    )


def schedule_service(service: Service) -> None:
    with schedule_lock:
        _add_interval_job(service.id, service.check_interval)
    logger.info(
        "Scheduled service %d (%s) every %ds", service.id, service.name, service.check_interval
    )


def unschedule_service(service_id: int) -> None:
    job_id = _job_id(service_id)
    with schedule_lock:
        if not scheduler.get_job(job_id):
            return
        scheduler.remove_job(job_id)
    logger.info("Unscheduled service %d", service_id)


def _active_intervals() -> dict[int, int]:
    with SessionLocal() as db:
        rows = db.query(Service.id, Service.check_interval).filter(Service.is_active)
        return {service_id: interval for service_id, interval in rows}


def reconcile_schedules(first_check_ids: Sequence[int] = ()) -> None:
    """Exactly one job per active service at its current interval (spec 003c RF-5).

    The database is read only once this has its turn, so it never undoes a newer request
    change. Jobs that are already correct are left alone, so their timers keep running.
    """
    with schedule_lock:
        active = _active_intervals()
        jobs = {
            int(job.id.removeprefix(_JOB_PREFIX)): job
            for job in scheduler.get_jobs()
            if job.id.startswith(_JOB_PREFIX)
        }
        changed = 0
        for service_id, interval in active.items():
            job = jobs.get(service_id)
            if job is None or getattr(job.trigger, "interval", None) != timedelta(seconds=interval):
                _add_interval_job(service_id, interval)
                changed += 1
        removed = jobs.keys() - active.keys()
        for service_id in removed:
            scheduler.remove_job(_job_id(service_id))
        for service_id in first_check_ids:
            schedule_first_check(service_id)
    logger.info(
        "Schedules reconciled: %d added or changed, %d removed, %d first check(s)",
        changed,
        len(removed),
        len(first_check_ids),
    )


def schedule_first_check(service_id: int) -> None:
    """One-off immediate check, exempt from the lateness cutoff (spec 003a RF-8).

    misfire_grace_time=None means "run no matter how late", so it is never skipped while it
    waits for a free worker. Interval jobs keep the scheduler defaults (RNF-1).
    """
    scheduler.add_job(
        check_service_by_id,
        trigger="date",
        run_date=datetime.now(UTC),
        id=f"first_check_{service_id}",
        args=[service_id],
        misfire_grace_time=None,
        replace_existing=True,
    )


def start_scheduler(first_check_ids: Sequence[int] = ()) -> None:
    db = SessionLocal()
    try:
        active_services = db.query(Service).filter(Service.is_active).all()
        for service in active_services:
            schedule_service(service)
        logger.info("Scheduler started with %d active service(s)", len(active_services))
    finally:
        db.close()

    for service_id in first_check_ids:
        schedule_first_check(service_id)
    scheduler.start()


def stop_scheduler() -> None:
    if scheduler.running:
        scheduler.shutdown(wait=False)
        logger.info("Scheduler stopped")
