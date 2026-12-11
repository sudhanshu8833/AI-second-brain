"""Scheduled jobs run in-process on python-telegram-bot's JobQueue (APScheduler).

Just after local midnight every day the month's rest days are rolled if the month has none
yet, so on the 1st the roll covers the whole month, and his profile is rebuilt (in code, no
model call) when this week has none yet.

The push engine ticks every minute (and once right after start). Each tick asks the policy
what may go out now, so a morning missed while the machine slept goes out on the first tick
after it wakes (until noon), and a restart never sends anything twice.

Reminders he asked for ("remind me in 5 hours") have their own tick every minute, on even when
writing first is switched off: they are his requests, not unasked messages.
"""

from __future__ import annotations

import logging
from datetime import datetime, time

from telegram.ext import Application, ContextTypes

from second_brain.bot.dispatch import Dispatcher
from second_brain.bot.handlers import send_replies
from second_brain.bot.knowing import refresh_profile
from second_brain.bot.push import Pusher
from second_brain.core.render import Reply
from second_brain.core.timeutil import local_date

log = logging.getLogger(__name__)

ROLL_AT = time(0, 1)
PUSH_EVERY_S = 60.0
PUSH_FIRST_S = 10.0
REMIND_FIRST_S = 5.0


def roll_rest_days(dispatcher: Dispatcher, now: datetime | None = None) -> None:
    store = dispatcher.store
    now = now or dispatcher.clock()
    days = store.ensure_rest_days(local_date(now, store.tz), dispatcher.rng, now)
    log.info("rest days for %s: %d set", now.astimezone(store.tz).strftime("%Y-%m"), len(days))


def register_jobs(
    app: Application,  # type: ignore[type-arg]
    dispatcher: Dispatcher,
    pusher: Pusher | None = None,
    chat_id: int | None = None,
) -> None:
    """Attach scheduled jobs to the application. With a pusher and its chat, the push tick."""

    async def roll(context: ContextTypes.DEFAULT_TYPE) -> None:
        roll_rest_days(dispatcher)
        try:
            refresh_profile(dispatcher.store, dispatcher.clock())
        except Exception:
            log.exception("profile refresh failed")

    assert app.job_queue is not None, "install python-telegram-bot[job-queue]"
    app.job_queue.run_daily(roll, ROLL_AT.replace(tzinfo=dispatcher.store.tz), name="rest-days")
    app.job_queue.run_once(roll, 0, name="rest-days-at-start")
    if pusher is None or chat_id is None:
        return

    async def remind(context: ContextTypes.DEFAULT_TYPE) -> None:
        async def send(replies: list[Reply]) -> None:
            await send_replies(context, chat_id, replies, dispatcher)

        try:
            await pusher.remind(send)
        except Exception:
            log.exception("reminder tick failed")

    app.job_queue.run_repeating(
        remind, interval=PUSH_EVERY_S, first=REMIND_FIRST_S, name="reminders"
    )
    if not pusher.enabled:
        log.info("push engine is off (SB_PUSH_ENABLED): nothing is sent unasked")
        return

    async def push(context: ContextTypes.DEFAULT_TYPE) -> None:
        async def send(replies: list[Reply]) -> None:
            await send_replies(context, chat_id, replies, dispatcher)

        try:
            await pusher.tick(send)
        except Exception:
            log.exception("push tick failed")

    app.job_queue.run_repeating(push, interval=PUSH_EVERY_S, first=PUSH_FIRST_S, name="push")
    policy = pusher.policy
    log.info(
        "push engine on: morning %s, nudge %s from %s, evening %s, review %s at %s on Sundays, "
        "quiet %s, cap %d a day (his dials from the chat applied; re-read every tick)",
        f"{policy.morning_at:%H:%M}",
        "on" if policy.nudges else "off",
        f"{policy.nudge_at:%H:%M}",
        f"{policy.evening_at:%H:%M}",
        "on" if policy.review else "off",
        f"{policy.review_at:%H:%M}",
        policy.quiet,
        policy.daily_cap,
    )
