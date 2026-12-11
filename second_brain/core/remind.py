"""Remind me later: when a reminder he asked for is due, and how it reads. Pure functions.

He asks in his own words ("remind me in 5 hours", "not now, tonight", "tomorrow morning",
"at 6"); the reading names the words and code turns them into a moment here, in his time zone,
with no model call. A time code cannot pin down ("later", "in a bit", "a few hours", a time
already past today) is never guessed: the dispatcher asks him when instead.

The rules for a moment:
- a delay ("in 5 hours", "in 30 mins", "2 days later", "for an hour", "in an hour and a half")
  counts from now;
- a clock time ("at 6pm", "18:30", "at 6") is the next time the clock shows it. A bare hour
  with no am or pm is whichever of the two comes first ("at 6" at 2 pm is 6 pm), unless a part
  of the day says which ("tonight at 10" is 22:00, "morning at 8" is 08:00);
- a part of the day stands for a fixed time: morning 09:00, noon 12:00, lunch 13:00,
  afternoon 15:00, evening 18:00, tonight and night 21:00. Unanchored ("in the morning") it
  rolls to tomorrow once past; anchored to today ("this evening", "tonight", "today at 5")
  and already past, it is unclear;
- a day ("tomorrow", "day after tomorrow", "monday", "next friday") with no time is that day's
  morning. A weekday names the next one, never today.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from second_brain.core.timeutil import long_day

ReminderStatus = Literal["pending", "fired", "done", "cancelled", "snoozed"]

# A reminder is at least this far off, and at most this far.
MIN_DELAY = timedelta(minutes=1)
MAX_DELAY = timedelta(days=365)
# A fired reminder this late says it is late (the machine slept or was off at its time).
LATE_AFTER = timedelta(minutes=15)
# The subject is kept this short.
SUBJECT_CHARS = 200

PARTS: dict[str, time] = {
    "morning": time(9, 0),
    "noon": time(12, 0),
    "midday": time(12, 0),
    "lunch": time(13, 0),
    "afternoon": time(15, 0),
    "evening": time(18, 0),
    "tonight": time(21, 0),
    "night": time(21, 0),
}
# Parts of the day after noon: a bare hour with one of these is pm.
_PM_PARTS = frozenset({"afternoon", "evening", "tonight", "night"})
_MORNING = PARTS["morning"]

ASK_WHEN = 'When should I remind you? Say "in 2 hours", "at 6pm" or "tomorrow morning".'

# Buttons under a fired reminder: snooze it again by one of these, or mark it done.
SNOOZE_CHOICES: tuple[tuple[str, str], ...] = (
    ("1h", "in 1 hour"),
    ("3h", "in 3 hours"),
    ("tmrw", "tomorrow morning"),
)


@dataclass(frozen=True)
class Reminder:
    """One reminder he asked for. `parent_id` is the reminder this one snoozes."""

    id: int
    subject: str
    due_at: datetime
    status: ReminderStatus
    created_at: datetime
    said: str | None = None
    fired_at: datetime | None = None
    parent_id: int | None = None


@dataclass(frozen=True)
class When:
    """A moment code pinned down. `span` is where in the text the time words were."""

    at: datetime
    span: tuple[int, int]


@dataclass(frozen=True)
class Unclear:
    """Why the words do not pin down a moment; the bot asks instead of guessing."""

    reason: str


# -- reading his time words ---------------------------------------------------------------

_NUMBER_WORDS = {
    "a": 1.0,
    "an": 1.0,
    "one": 1.0,
    "two": 2.0,
    "three": 3.0,
    "four": 4.0,
    "five": 5.0,
    "six": 6.0,
    "seven": 7.0,
    "eight": 8.0,
    "nine": 9.0,
    "ten": 10.0,
    "eleven": 11.0,
    "twelve": 12.0,
    "fifteen": 15.0,
    "twenty": 20.0,
    "thirty": 30.0,
    "forty": 40.0,
    "forty-five": 45.0,
    "ninety": 90.0,
    "couple": 2.0,
    "a couple": 2.0,
    "a couple of": 2.0,
    "couple of": 2.0,
}
_UNITS: dict[str, timedelta] = {
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
    "week": timedelta(weeks=1),
}
_UNIT = r"(?P<unit>minutes?|mins?|m|hours?|hrs?|hr|h|days?|d|weeks?|wks?|w)"
_AMOUNT = (
    r"(?P<n>\d+(?:\.\d+)?|a\s+couple(?:\s+of)?|couple(?:\s+of)?|forty-five|an?|one|two|three"
    r"|four|five|six|seven|eight|nine|ten|eleven|twelve|fifteen|twenty|thirty|forty|ninety)"
)
# "1 hour", "1.5 hours", "an hour and a half", "1h30", "1 hour 30 min", "2 and a half hours".
_DURATION = (
    rf"{_AMOUNT}(?P<andhalf1>\s+and\s+a\s+half)?\s*{_UNIT}(?![a-z])"
    r"(?P<andhalf2>\s+and\s+a\s+half)?"
    r"(?:\s*(?:and\s+)?(?P<extra>\d{1,2})\s*(?:minutes?|mins?|m)?(?![a-z0-9]))?"
)
_HALF_HOUR = r"(?P<half>half\s+an?\s+hour)"
_RELATIVE = [
    # "in 5 hours", "after 30 mins", "within an hour", "in half an hour"
    re.compile(
        rf"\b(?:in|after|within)\s+(?:about\s+|around\s+|another\s+)?(?:{_HALF_HOUR}|{_DURATION})"
    ),
    # "5 hours later", "30 mins from now"
    re.compile(rf"(?:{_HALF_HOUR}|\b{_DURATION})\s+(?:later|from\s+now)\b"),
    # "snooze for 2 hours", "for 30 min"
    re.compile(rf"\bfor\s+(?:another\s+)?(?:{_HALF_HOUR}|{_DURATION})"),
    # a bare duration, as an answer to "when?" or "snooze 30m"; never "a day" ("what a day")
    re.compile(rf"(?:{_HALF_HOUR}|\b(?!a\s){_DURATION})"),
]
_VAGUE = re.compile(
    r"\b(?:later|soon|sometime|some\s+time|in\s+a\s+(?:bit|while|sec|moment|minute)"
    r"|after\s+a\s+while|a\s+few|few|several|some\s+(?:hours|minutes|days)|eventually)\b"
)
_WEEKDAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_WEEKDAY = re.compile(
    r"\b(?:on\s+)?(?P<next>next\s+|this\s+(?:coming\s+)?)?"
    r"(?P<wd>monday|tuesday|wednesday|thursday|friday|saturday|sunday)\b"
)
_DAY = re.compile(r"\b(?P<day>day\s+after\s+tomorrow|tomorrow|tmrw|tmr|tomorow|today)\b")
_CLOCK = re.compile(
    r"(?:(?P<at>\bat|\bby|\baround|@)\s*)?\b(?P<h>\d{1,2})(?:[:.](?P<m>\d{2}))?\s*"
    r"(?P<ampm>a\.?\s?m\.?|p\.?\s?m\.?)?(?![\w:])"
)
_PART = re.compile(
    r"\b(?P<this>this\s+|in\s+the\s+|at\s+|tomorrow\s+|tmrw\s+)?"
    r"(?P<part>morning|noon|midday|lunch(?:time)?|afternoon|evening|tonight|night)\b"
)


def _amount(match: re.Match[str]) -> timedelta | None:
    if match.groupdict().get("half"):
        return timedelta(minutes=30)
    raw = re.sub(r"\s+", " ", match.group("n"))
    n = float(raw) if raw[0].isdigit() else _NUMBER_WORDS.get(raw)
    if n is None:
        return None
    if match.group("andhalf1") or match.group("andhalf2"):
        n += 0.5
    unit = match.group("unit")
    if unit.startswith("mi") or unit == "m":
        base = _UNITS["minute"]
    elif unit.startswith("h"):
        base = _UNITS["hour"]
    elif unit.startswith("d"):
        base = _UNITS["day"]
    else:
        base = _UNITS["week"]
    delay = base * n
    if match.group("extra") and base == _UNITS["hour"]:
        delay += timedelta(minutes=int(match.group("extra")))
    return delay


def _relative(text: str) -> tuple[timedelta, tuple[int, int]] | None:
    for pattern in _RELATIVE:
        for match in pattern.finditer(text):
            delay = _amount(match)
            if delay is not None:
                return delay, match.span()
    return None


@dataclass(frozen=True)
class _Clock:
    hour: int
    minute: int
    ampm: str | None
    span: tuple[int, int]


def _clock(text: str) -> _Clock | None:
    """A clock time: "6pm", "6:30 pm", "18:30", "at 6". A bare number needs "at" before it."""
    for match in _CLOCK.finditer(text):
        hour = int(match.group("h"))
        minute = int(match.group("m") or 0)
        ampm = match.group("ampm")
        if not (match.group("at") or ampm or match.group("m")):
            continue
        if minute > 59 or hour > 23 or (ampm and not 1 <= hour <= 12):
            continue
        # "in 5 hours" or "30 mins" is a delay, not a clock time.
        after = text[match.end() :].lstrip()
        if not ampm and re.match(r"(?:minutes?|mins?|hours?|hrs?|h|m|days?|weeks?)\b", after):
            continue
        side = None
        if ampm:
            side = "pm" if ampm.replace(".", "").replace(" ", "").startswith("p") else "am"
        return _Clock(hour, minute, side, match.span())
    return None


def _next_weekday(today: date, weekday: int) -> date:
    ahead = (weekday - today.weekday()) % 7
    return today + timedelta(days=ahead or 7)


def resolve_when(text: str, now: datetime, tz: ZoneInfo) -> When | Unclear:
    """The moment his words name, in his time zone, or why they don't name one."""
    t = " ".join(text.lower().replace("’", "'").split())
    if not t:
        return Unclear("no time given")
    rel = _relative(t)
    if rel is not None:
        delay, span = rel
        return _checked(now + delay, now, span)

    day_match = _DAY.search(t)
    weekday_match = _WEEKDAY.search(t)
    clock = _clock(t)
    part_match = _PART.search(t)
    if not (day_match or weekday_match or clock or part_match):
        if _VAGUE.search(t):
            return Unclear("no time given")
        return Unclear("no time I can read")
    spans = [m.span() for m in (day_match, weekday_match, part_match) if m is not None]
    if clock is not None:
        spans.append(clock.span)
    span = (min(s[0] for s in spans), max(s[1] for s in spans))

    today = now.astimezone(tz).date()
    day, anchored_today, part = _day_and_part(day_match, weekday_match, part_match, today)
    at_times = _times_of_day(clock, part, named_day=day is not None)
    if day is not None:
        future = [m for m in (datetime.combine(day, a, tz) for a in at_times) if m > now]
        if not future:
            if anchored_today:
                return Unclear("that time has passed today")
            return Unclear("that time has passed")
        return _checked(min(future), now, span)
    # No day named: today if still ahead, else tomorrow.
    moments = []
    for a in at_times:
        m = datetime.combine(today, a, tz)
        moments.append(m if m > now else datetime.combine(today + timedelta(days=1), a, tz))
    return _checked(min(moments), now, span)


def _day_and_part(
    day_match: re.Match[str] | None,
    weekday_match: re.Match[str] | None,
    part_match: re.Match[str] | None,
    today: date,
) -> tuple[date | None, bool, str | None]:
    """The day named (None: not named), whether it is today by his words, and the part of day."""
    anchored_today = False
    day: date | None = None
    if day_match is not None:
        word = day_match.group("day")
        if word == "today":
            day, anchored_today = today, True
        elif word.startswith("day after"):
            day = today + timedelta(days=2)
        else:
            day = today + timedelta(days=1)
    elif weekday_match is not None:
        day = _next_weekday(today, _WEEKDAYS.index(weekday_match.group("wd")))
    part: str | None = None
    if part_match is not None:
        part = part_match.group("part")
        if part.startswith("lunch"):
            part = "lunch"
        prefix = (part_match.group("this") or "").strip()
        if (part == "tonight" or prefix == "this") and day is None:
            day, anchored_today = today, True
        if prefix in ("tomorrow", "tmrw") and day is None:
            day = today + timedelta(days=1)
    return day, anchored_today, part


def _times_of_day(clock: _Clock | None, part: str | None, *, named_day: bool) -> list[time]:
    """The clock times the words may mean; the caller takes the first one still ahead."""
    if clock is None:
        return [PARTS[part] if part is not None else _MORNING]
    hour = clock.hour
    if clock.ampm == "pm" and hour < 12:
        hour += 12
    elif clock.ampm == "am" and hour == 12:
        hour = 0
    if clock.ampm is not None or hour > 12 or hour == 0:
        hours = [hour]
    elif part in _PM_PARTS:
        hours = [hour + 12 if hour < 12 else hour]
    elif part == "morning":
        hours = [hour % 12]
    elif named_day:
        # A bare hour on a named day: 7 to 11 in the morning, 12 noon, 1 to 6 after it.
        hours = [hour if 7 <= hour <= 12 else hour + 12]
    else:
        # A bare hour today: whichever of am and pm comes first.
        hours = [hour % 12, hour % 12 + 12]
    return [time(h, clock.minute) for h in hours]


def _checked(at: datetime, now: datetime, span: tuple[int, int]) -> When | Unclear:
    if at - now < MIN_DELAY:
        return Unclear("that is now")
    if at - now > MAX_DELAY:
        return Unclear("that is more than a year away")
    return When(at, span)


_FILLER = re.compile(
    r"\b(?:ok(?:ay)?|sure|yes|yeah|yep|fine|then|please|pls|plz|maybe|perhaps|just|make\s+it"
    r"|let'?s\s+say|say|remind\s+me|snooze|again|instead|actually|no|not\s+now|how\s+about"
    r"|sometime|some\s+time|after|at|on|in|by|around|about|ish)\b"
)


def time_only(text: str, when: When) -> bool:
    """The message is only a time ("6pm", "make it in 2 hours", "tomorrow morning please"),
    so it answers "when?" without a model call."""
    t = " ".join(text.lower().replace("’", "'").split())
    rest = t[: when.span[0]] + " " + t[when.span[1] :]
    rest = _FILLER.sub(" ", rest)
    return not re.sub(r"[\s.,!?;:\-]+", "", rest)


def strip_when(text: str, when: When) -> str:
    """The text with the time words taken out: "call mom at 6pm" -> "call mom"."""
    t = " ".join(text.replace("’", "'").split())
    rest = (t[: when.span[0]] + " " + t[when.span[1] :]).strip(" ,.;:-")
    return " ".join(rest.split())


# -- how it reads -------------------------------------------------------------------------


def when_text(at: datetime, now: datetime, tz: ZoneInfo) -> str:
    """'today at 18:00', 'tomorrow (Sat 12 Dec) at 09:00', 'Mon 14 Dec at 09:00'."""
    local = at.astimezone(tz)
    days = (local.date() - now.astimezone(tz).date()).days
    clock = f"{local:%H:%M}"
    if days == 0:
        return f"today at {clock}"
    if days == 1:
        return f"tomorrow ({long_day(local.date())}) at {clock}"
    return f"{long_day(local.date())} at {clock}"


def delay_text(at: datetime, now: datetime) -> str:
    """'in 5 hours', 'in 1 hour 30 min', 'in 2 days'."""
    minutes = max(1, round((at - now).total_seconds() / 60))
    if minutes < 60:
        return f"in {minutes} min"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        h = f"{hours} hour" + ("s" if hours != 1 else "")
        return f"in {h} {mins} min" if mins else f"in {h}"
    days = round(minutes / (60 * 24))
    return f"in {days} day" + ("s" if days != 1 else "")


def set_text(subject: str, at: datetime, now: datetime, tz: ZoneInfo) -> str:
    return f"Okay, I'll remind you {when_text(at, now, tz)} ({delay_text(at, now)}): {subject}"


def fired_text(reminder: Reminder, now: datetime, tz: ZoneInfo) -> str:
    """What goes out at the due time. Late (the machine was asleep or off) says so."""
    text = f"⏰ Earlier you asked me to remind you: {reminder.subject}"
    if now - reminder.due_at >= LATE_AFTER:
        due = reminder.due_at.astimezone(tz)
        same_day = due.date() == now.astimezone(tz).date()
        when = f"{due:%H:%M}" if same_day else f"{long_day(due.date())} {due:%H:%M}"
        text += f"\n(It was due at {when}; I couldn't send it then.)"
    return text


def clean_subject(text: str) -> str:
    """One line, no leading "to", at most SUBJECT_CHARS."""
    flat = " ".join(text.split()).strip(" ,.;:-")
    flat = re.sub(r"^(?:to|about|that)\s+", "", flat, flags=re.I)
    if len(flat) > SUBJECT_CHARS:
        flat = flat[: SUBJECT_CHARS - 1].rsplit(" ", 1)[0] + "…"
    return flat
