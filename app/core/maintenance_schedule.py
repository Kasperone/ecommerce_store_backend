"""In-app schedule for the maintenance scripts.

The script modules stay the process entry points. This schedule calls each
script's ``main`` on a fixed interval, and only when
``settings.MAINTENANCE_SCHEDULER_ENABLED`` is true. The default is false, so a
dev server does not send mail, charge a card, or call VIES.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta

from app.core.config import settings

logger = logging.getLogger(__name__)

# Abandoned-cart thresholds are in hours, so hourly matches the script's cadence.
# The other three move on day boundaries (due dates, confirmation age).
_ABANDONED_CART_INTERVAL = timedelta(hours=1)
_DAILY_INTERVAL = timedelta(days=1)


@dataclass(frozen=True)
class MaintenanceJob:
    """One maintenance script and how often the in-app schedule runs it."""

    name: str
    interval: timedelta
    run: Callable[[], None]


def maintenance_jobs() -> tuple[MaintenanceJob, ...]:
    """The four maintenance scripts, in run order."""
    from app.scripts.charge_net_terms_orders import main as charge_net_terms_orders
    from app.scripts.recheck_vies import main as recheck_vies
    from app.scripts.send_abandoned_cart_emails import main as send_abandoned_cart_emails
    from app.scripts.send_net_terms_reminders import main as send_net_terms_reminders

    return (
        MaintenanceJob(
            "send_abandoned_cart_emails",
            _ABANDONED_CART_INTERVAL,
            send_abandoned_cart_emails,
        ),
        MaintenanceJob(
            "send_net_terms_reminders",
            _DAILY_INTERVAL,
            send_net_terms_reminders,
        ),
        MaintenanceJob(
            "charge_net_terms_orders",
            _DAILY_INTERVAL,
            charge_net_terms_orders,
        ),
        MaintenanceJob(
            "recheck_vies",
            _DAILY_INTERVAL,
            recheck_vies,
        ),
    )


def due_jobs(
    jobs: Sequence[MaintenanceJob],
    last_ran: Mapping[str, float],
    now: float,
) -> list[MaintenanceJob]:
    """Jobs with no prior run, or whose interval has elapsed since ``last_ran``."""
    due: list[MaintenanceJob] = []
    for job in jobs:
        previous = last_ran.get(job.name)
        if previous is None or now - previous >= job.interval.total_seconds():
            due.append(job)
    return due


def seconds_until_next(
    jobs: Sequence[MaintenanceJob],
    last_ran: Mapping[str, float],
    now: float,
) -> float:
    """Seconds until the soonest job is due. Zero when any job has never run."""
    waits: list[float] = []
    for job in jobs:
        previous = last_ran.get(job.name)
        if previous is None:
            return 0.0
        waits.append(max(0.0, job.interval.total_seconds() - (now - previous)))
    return min(waits) if waits else 0.0


def _invoke(job: MaintenanceJob) -> None:
    try:
        job.run()
    except Exception:
        logger.exception("Maintenance job %s failed", job.name)


async def maintenance_loop(
    jobs: Sequence[MaintenanceJob] | None = None,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> None:
    """Run due jobs, then sleep until the next one is due. Repeats until cancelled."""
    scheduled = tuple(jobs) if jobs is not None else maintenance_jobs()
    last_ran: dict[str, float] = {}
    while True:
        now = clock()
        for job in due_jobs(scheduled, last_ran, now):
            logger.info("Running maintenance job %s", job.name)
            await asyncio.to_thread(_invoke, job)
            # Stamp even after a failure so a raising job waits out its interval
            # instead of tight-looping the process.
            last_ran[job.name] = now
        await sleep(seconds_until_next(scheduled, last_ran, clock()))


def _log_task_error(task: asyncio.Task[None]) -> None:
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error("Maintenance scheduler stopped", exc_info=exc)


def start_maintenance_scheduler() -> asyncio.Task[None] | None:
    """Start the schedule on the running loop when the setting is on.

    Returns ``None`` when ``MAINTENANCE_SCHEDULER_ENABLED`` is false. Call this
    from the FastAPI lifespan, which is already inside the event loop.
    """
    if not settings.MAINTENANCE_SCHEDULER_ENABLED:
        logger.info("Maintenance scheduler is off (MAINTENANCE_SCHEDULER_ENABLED=false)")
        return None
    task = asyncio.create_task(maintenance_loop(), name="maintenance-scheduler")
    task.add_done_callback(_log_task_error)
    logger.info("Maintenance scheduler started")
    return task


async def stop_maintenance_scheduler(task: asyncio.Task[None] | None) -> None:
    """Cancel a task from ``start_maintenance_scheduler`` and wait for it to finish."""
    if task is None:
        return
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        return
