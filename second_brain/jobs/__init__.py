"""Scheduled jobs run in-process on python-telegram-bot's JobQueue (APScheduler).

Slices 0 and 1 schedule nothing: mood expiry and the 30-minute list context are computed at
read time. The Monday 09:00, Sunday 18:00 and daily 08:30 IST sends arrive with slice 2.
"""

from __future__ import annotations

from telegram.ext import Application


def register_jobs(app: Application) -> None:  # type: ignore[type-arg]
    """Attach scheduled jobs to the application. None exist yet."""
    del app
