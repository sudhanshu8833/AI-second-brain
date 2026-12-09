"""Scheduled jobs run in-process on python-telegram-bot's JobQueue (APScheduler).

Just after local midnight every day the month's rest days are rolled if the month has none
yet, so on the 1st the roll covers the whole month. The morning ping arrives in a later phase.
"""

from __future__ import annotations

import logging
from datetime import datetime, time

from telegram.ext import Application, ContextTypes

from second_brain.bot.dispatch import Dispatcher
from second_brain.core.timeutil import local_date

log = logging.getLogger(__name__)

ROLL_AT = time(0, 1)


def roll_rest_days(dispatcher: Dispatcher, now: datetime | None = None) -> None:
    store = dispatcher.store
    now = now or dispatcher.clock()
    days = store.ensure_rest_days(local_date(now, store.tz), dispatcher.rng, now)
    log.info("rest days for %s: %d set", now.astimezone(store.tz).strftime("%Y-%m"), len(days))


def register_jobs(app: Application, dispatcher: Dispatcher) -> None:  # type: ignore[type-arg]
    """Attach scheduled jobs to the application."""

    async def roll(context: ContextTypes.DEFAULT_TYPE) -> None:
        roll_rest_days(dispatcher)

    assert app.job_queue is not None, "install python-telegram-bot[job-queue]"
    app.job_queue.run_daily(roll, ROLL_AT.replace(tzinfo=dispatcher.store.tz), name="rest-days")
    app.job_queue.run_once(roll, 0, name="rest-days-at-start")
