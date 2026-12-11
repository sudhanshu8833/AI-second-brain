"""Reading his time words into a moment, in code: core.remind."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from second_brain.core.remind import (
    Reminder,
    Unclear,
    When,
    clean_subject,
    delay_text,
    fired_text,
    resolve_when,
    set_text,
    strip_when,
    time_only,
    when_text,
)
from tests.conftest import IST

# Friday 11 Dec 2026, 14:00 in Kolkata.
NOW = datetime(2026, 12, 11, 14, 0, tzinfo=IST)


def at(day: int, hh: int, mm: int = 0) -> datetime:
    return datetime(2026, 12, day, hh, mm, tzinfo=IST)


def when(text: str, now: datetime = NOW) -> datetime:
    result = resolve_when(text, now, IST)
    assert isinstance(result, When), (text, result)
    return result.at


def unclear(text: str, now: datetime = NOW) -> str:
    result = resolve_when(text, now, IST)
    assert isinstance(result, Unclear), (text, result)
    return result.reason


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("in 5 hours", NOW + timedelta(hours=5)),
        ("in 30 mins", NOW + timedelta(minutes=30)),
        ("in 30m", NOW + timedelta(minutes=30)),
        ("in 2 days", NOW + timedelta(days=2)),
        ("in a week", NOW + timedelta(weeks=1)),
        ("in an hour", NOW + timedelta(hours=1)),
        ("in one hour", NOW + timedelta(hours=1)),
        ("in half an hour", NOW + timedelta(minutes=30)),
        ("in an hour and a half", NOW + timedelta(minutes=90)),
        ("in 1.5 hours", NOW + timedelta(minutes=90)),
        ("in 1h30", NOW + timedelta(minutes=90)),
        ("in 1 hour 30 min", NOW + timedelta(minutes=90)),
        ("in a couple of hours", NOW + timedelta(hours=2)),
        ("after 45 minutes", NOW + timedelta(minutes=45)),
        ("2 hours later", NOW + timedelta(hours=2)),
        ("20 min from now", NOW + timedelta(minutes=20)),
        ("snooze for 2 hrs", NOW + timedelta(hours=2)),
        ("snooze 10 min", NOW + timedelta(minutes=10)),
        ("not now, remind me in 5 hours please", NOW + timedelta(hours=5)),
    ],
)
def test_a_delay_counts_from_now(text: str, expected: datetime) -> None:
    assert when(text) == expected


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("at 6pm", at(11, 18)),
        ("6:30 pm", at(11, 18, 30)),
        ("at 6.30pm", at(11, 18, 30)),
        ("18:30", at(11, 18, 30)),
        ("at 9am", at(12, 9)),  # 9 am has passed today: tomorrow's
        ("at 1pm", at(12, 13)),
        ("at 6", at(11, 18)),  # a bare hour: the first of 6 am and 6 pm still ahead
        ("at 11", at(11, 23)),
        ("at 3", at(11, 15)),
        ("12am", at(12, 0)),
        ("tonight", at(11, 21)),
        ("tonight at 10", at(11, 22)),
        ("this evening", at(11, 18)),
        ("evening at 7", at(11, 19)),
        ("in the morning", at(12, 9)),
        ("morning", at(12, 9)),
        ("tomorrow", at(12, 9)),
        ("tomorrow morning", at(12, 9)),
        ("tmrw morning at 8", at(12, 8)),
        ("tomorrow at 9", at(12, 9)),
        ("tomorrow at 6", at(12, 18)),  # a named day: 1 to 6 is after noon
        ("tomorrow at 6am", at(12, 6)),
        ("tomorrow evening", at(12, 18)),
        ("tomorrow night", at(12, 21)),
        ("day after tomorrow", at(13, 9)),
        ("monday", at(14, 9)),
        ("on monday at 4pm", at(14, 16)),
        ("next friday", at(18, 9)),  # today is a Friday: never today
        ("friday evening", at(18, 18)),
    ],
)
def test_a_moment_in_his_time_zone(text: str, expected: datetime) -> None:
    assert when(text) == expected


def test_a_clock_time_is_his_clock_not_the_servers() -> None:
    # 14:00 in Kolkata is 08:30 UTC; "at 6pm" is 18:00 Kolkata whatever zone `now` is in.
    assert when("at 6pm", NOW.astimezone(UTC)) == at(11, 18)


@pytest.mark.parametrize(
    "text",
    ["later", "in a bit", "in a while", "soon", "a few hours", "in a few hours", "sometime", ""],
)
def test_vague_words_are_not_a_time(text: str) -> None:
    assert unclear(text) == "no time given"


@pytest.mark.parametrize("text", ["whenever", "after the gym", "what a day"])
def test_words_with_no_time_in_them(text: str) -> None:
    assert unclear(text) == "no time I can read"


def test_a_time_today_that_has_passed_is_asked_about_not_moved() -> None:
    assert unclear("this morning") == "that time has passed today"
    assert unclear("today at 1pm") == "that time has passed today"
    assert unclear("tonight", at(11, 22)) == "that time has passed today"
    # Unanchored, it is the next one.
    assert when("at 1pm") == at(12, 13)


def test_too_soon_or_too_far() -> None:
    assert unclear("in 0 minutes") == "that is now"
    assert unclear("in 400 days") == "that is more than a year away"


def test_a_bare_number_is_not_a_clock_time() -> None:
    # "10K steps" and "2 tasks" carry numbers, but no time.
    assert unclear("do 10K steps") == "no time I can read"
    assert when("do 10K steps at 7pm") == at(11, 19)


def test_time_only_tells_a_bare_answer_from_a_sentence() -> None:
    for text in ["6pm", "make it 6pm", "in 2 hours please", "ok tomorrow morning", "at 6 then"]:
        result = resolve_when(text, NOW, IST)
        assert isinstance(result, When) and time_only(text, result), text
    for text in ["call mom at 6pm", "do 10K steps in 5 hours"]:
        result = resolve_when(text, NOW, IST)
        assert isinstance(result, When) and not time_only(text, result), text


def test_strip_when_leaves_the_subject() -> None:
    result = resolve_when("call mom at 6pm", NOW, IST)
    assert isinstance(result, When)
    assert strip_when("call mom at 6pm", result) == "call mom"


def test_how_a_reminder_reads() -> None:
    assert when_text(at(11, 18), NOW, IST) == "today at 18:00"
    assert when_text(at(12, 9), NOW, IST) == "tomorrow (Sat 12 Dec) at 09:00"
    assert when_text(at(14, 9), NOW, IST) == "Mon 14 Dec at 09:00"
    assert delay_text(NOW + timedelta(minutes=30), NOW) == "in 30 min"
    assert delay_text(NOW + timedelta(hours=5), NOW) == "in 5 hours"
    assert delay_text(NOW + timedelta(minutes=90), NOW) == "in 1 hour 30 min"
    assert delay_text(NOW + timedelta(days=2), NOW) == "in 2 days"
    assert (
        set_text("do 10K steps", at(11, 19), NOW, IST)
        == "Okay, I'll remind you today at 19:00 (in 5 hours): do 10K steps"
    )


def test_a_late_reminder_says_so() -> None:
    reminder = Reminder(1, "do 10K steps", at(11, 19), "pending", NOW)
    assert fired_text(reminder, at(11, 19, 1), IST) == (
        "⏰ Earlier you asked me to remind you: do 10K steps"
    )
    assert fired_text(reminder, at(12, 7), IST).endswith(
        "(It was due at Fri 11 Dec 19:00; I couldn't send it then.)"
    )


def test_clean_subject() -> None:
    assert clean_subject("  to call   mom. ") == "call mom"
    assert len(clean_subject("x " * 300)) <= 200
