"""The monthly rest-day roll: 3 random distinct days, any weekday. Pure functions."""

from __future__ import annotations

import calendar
import random
from datetime import date

REST_DAYS_PER_MONTH = 3


def month_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def roll_rest_days(
    from_day: date, rng: random.Random, count: int = REST_DAYS_PER_MONTH
) -> list[date]:
    """Pick `count` distinct days from `from_day` to the end of its month, sorted.

    Rolled on the 1st this is the whole month. Rolled late (the bot was down on the 1st) it
    picks among the days left, so the month still gets its rest days.
    """
    last = calendar.monthrange(from_day.year, from_day.month)[1]
    days = [date(from_day.year, from_day.month, d) for d in range(from_day.day, last + 1)]
    return sorted(rng.sample(days, min(count, len(days))))
