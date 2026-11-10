"""Time helpers. Storage is UTC text; display and calendar logic use the captain's zone."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


def to_db(ts: datetime) -> str:
    """UTC text for storage. `ts` must be timezone-aware."""
    if ts.tzinfo is None:
        raise ValueError("naive datetime")
    return ts.astimezone(UTC).strftime(TS_FORMAT)


def from_db(text: str) -> datetime:
    return datetime.strptime(text, TS_FORMAT).replace(tzinfo=UTC)


def local_date(ts: datetime, tz: ZoneInfo) -> date:
    return ts.astimezone(tz).date()


def iso_week(day: date) -> str:
    """ISO week label, e.g. '2026-W46'. Weeks start Monday in the captain's zone."""
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02d}"


def week_bounds(week: str, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """UTC [start, end) of an ISO week label, Monday 00:00 local to next Monday 00:00 local."""
    year_s, week_s = week.split("-W")
    monday = date.fromisocalendar(int(year_s), int(week_s), 1)
    start = datetime(monday.year, monday.month, monday.day, tzinfo=tz)
    end = start + timedelta(days=7)
    return start.astimezone(UTC), end.astimezone(UTC)


def next_monday(day: date) -> date:
    return day + timedelta(days=7 - day.weekday())


def short_day(day: date, today: date) -> str:
    """'Fri' within the coming week, else '14 Nov'; 'today'/'overdue' where it says more."""
    delta = (day - today).days
    if delta < 0:
        return "overdue"
    if delta == 0:
        return "today"
    if delta < 7:
        return day.strftime("%a")
    return f"{day.day} {day.strftime('%b')}"


def long_day(day: date) -> str:
    """'Fri 14 Nov'."""
    return f"{day.strftime('%a')} {day.day} {day.strftime('%b')}"
