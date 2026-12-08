"""The in-app maintenance schedule calls each script, and stays off by default."""

from __future__ import annotations

import asyncio

import app.core.maintenance_schedule as schedule
import app.scripts.charge_net_terms_orders as charge_net_terms_orders
import app.scripts.recheck_vies as recheck_vies
import app.scripts.send_abandoned_cart_emails as send_abandoned_cart_emails
import app.scripts.send_net_terms_reminders as send_net_terms_reminders
from app.core.config import Settings
from tests.unit.test_config import _build

_JOB_NAMES = (
    "send_abandoned_cart_emails",
    "send_net_terms_reminders",
    "charge_net_terms_orders",
    "recheck_vies",
)


def test_default_leaves_the_scheduler_off(monkeypatch):
    """A dev server must not start the schedule unless the setting is turned on."""
    monkeypatch.delenv("MAINTENANCE_SCHEDULER_ENABLED", raising=False)
    assert Settings.model_fields["MAINTENANCE_SCHEDULER_ENABLED"].default is False
    assert _build().MAINTENANCE_SCHEDULER_ENABLED is False

    monkeypatch.setattr(schedule.settings, "MAINTENANCE_SCHEDULER_ENABLED", False)

    def _unexpected_loop():
        raise AssertionError("maintenance loop must not start when the setting is off")

    monkeypatch.setattr(schedule, "maintenance_loop", _unexpected_loop)
    assert schedule.start_maintenance_scheduler() is None


async def test_app_lifespan_stays_quiet_by_default(monkeypatch):
    """Booting the app with the default setting must not call a maintenance script."""
    from app.main import app, lifespan

    monkeypatch.setattr(schedule.settings, "MAINTENANCE_SCHEDULER_ENABLED", False)
    calls: list[str] = []

    def _run() -> None:
        calls.append("ran")

    monkeypatch.setattr(send_abandoned_cart_emails, "main", _run)
    monkeypatch.setattr(send_net_terms_reminders, "main", _run)
    monkeypatch.setattr(charge_net_terms_orders, "main", _run)
    monkeypatch.setattr(recheck_vies, "main", _run)
    async with lifespan(app):
        pass
    assert calls == []


async def test_schedule_invokes_each_job(monkeypatch):
    """One tick runs every maintenance script; an hour later only the hourly job."""
    calls: list[str] = []

    def _recorder(name: str):
        def _run() -> None:
            calls.append(name)

        return _run

    monkeypatch.setattr(send_abandoned_cart_emails, "main", _recorder("send_abandoned_cart_emails"))
    monkeypatch.setattr(send_net_terms_reminders, "main", _recorder("send_net_terms_reminders"))
    monkeypatch.setattr(charge_net_terms_orders, "main", _recorder("charge_net_terms_orders"))
    monkeypatch.setattr(recheck_vies, "main", _recorder("recheck_vies"))

    now = {"t": 0.0}

    def clock() -> float:
        return now["t"]

    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)
        if len(slept) == 1:
            now["t"] += seconds
            return
        raise asyncio.CancelledError

    try:
        await schedule.maintenance_loop(clock=clock, sleep=sleep)
    except asyncio.CancelledError:
        pass
    else:
        raise AssertionError("schedule must keep running until cancelled")

    assert calls == [
        *_JOB_NAMES,
        "send_abandoned_cart_emails",
    ]
    assert slept[0] == 3600


async def test_enabled_setting_starts_the_loop(monkeypatch):
    monkeypatch.setattr(schedule.settings, "MAINTENANCE_SCHEDULER_ENABLED", True)

    async def _idle() -> None:
        await asyncio.sleep(3600)

    monkeypatch.setattr(schedule, "maintenance_loop", _idle)
    task = schedule.start_maintenance_scheduler()
    try:
        assert task is not None
    finally:
        await schedule.stop_maintenance_scheduler(task)
    assert task is not None
    assert task.cancelled()
