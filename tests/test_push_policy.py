"""The push policy and the nudge planner, as pure functions: caps, quiet hours, rest days,
catch-up until noon, the once-a-week rule, snoozes and demotion."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, datetime, time, timedelta
from typing import Any

import pytest

from second_brain.core.model import Item
from second_brain.core.push import (
    DayFacts,
    NudgeRecord,
    PushKind,
    PushPolicy,
    Window,
    decide,
    demoted_kinds,
    plan_nudge,
)
from tests.conftest import IST, make_item

DAY = date(2026, 12, 10)  # a Thursday
POLICY = PushPolicy()  # morning 07:00, nudge 13:00, evening 21:00, quiet 22:00-08:00, cap 3


def at(hh: int, mm: int = 0, day: date = DAY) -> datetime:
    return datetime(day.year, day.month, day.day, hh, mm, tzinfo=IST)


def facts(
    now: datetime,
    *,
    rest_day: bool = False,
    sent: tuple[PushKind, ...] = (),
    extra: int = 0,
    plan_seen: bool = False,
    last_inbound: datetime | None = None,
) -> DayFacts:
    return DayFacts(
        now=now,
        rest_day=rest_day,
        sent=frozenset(sent),
        sent_count=len(sent) + extra,
        plan_seen=plan_seen,
        last_inbound=last_inbound,
    )


def sends(kind: PushKind, f: DayFacts, policy: PushPolicy = POLICY) -> bool:
    return decide(kind, f, policy).send


@pytest.mark.parametrize(
    ("t", "inside"),
    [
        (time(21, 59), False),
        (time(22, 0), True),
        (time(3, 0), True),
        (time(7, 59), True),
        (time(8, 0), False),
        (time(13, 0), False),
    ],
)
def test_quiet_hours_wrap_past_midnight(t: time, inside: bool) -> None:
    assert Window(time(22), time(8)).contains(t) is inside


def test_a_same_day_window_and_an_empty_one() -> None:
    assert Window(time(13), time(14)).contains(time(13, 30))
    assert not Window(time(13), time(14)).contains(time(14))
    assert not Window(time(9), time(9)).contains(time(9))


# -- the morning note -----------------------------------------------------------------------


def test_the_morning_note_goes_at_its_hour_even_inside_quiet_hours() -> None:
    assert not sends("morning", facts(at(6, 59)))
    assert POLICY.quiet.contains(time(7, 0))  # 07:00 is in quiet hours...
    assert sends("morning", facts(at(7, 0)))  # ...and the fixed digest still goes out


def test_a_missed_morning_is_caught_up_until_noon_only() -> None:
    assert sends("morning", facts(at(11, 59)))
    decision = decide("morning", facts(at(12, 0)), POLICY)
    assert not decision.send and "noon" in decision.reason


def test_the_morning_note_goes_once() -> None:
    assert not sends("morning", facts(at(8), sent=("morning",)))


def test_no_morning_note_when_he_already_asked_for_his_plan() -> None:
    assert not sends("morning", facts(at(7, 30), plan_seen=True))


def test_a_rest_day_sends_the_rest_note_and_nothing_else() -> None:
    decision = decide("morning", facts(at(7), rest_day=True), POLICY)
    assert decision.send and decision.reason == "the rest note"
    assert not sends("nudge", facts(at(14), rest_day=True, sent=("morning",)))
    assert not sends("evening", facts(at(21), rest_day=True, sent=("morning",)))


# -- the daily cap --------------------------------------------------------------------------


def test_the_daily_cap_holds_for_every_kind() -> None:
    full = facts(at(21), sent=("morning", "nudge"), extra=1)  # three out today
    for kind in ("morning", "evening", "nudge"):
        decision = decide(kind, replace(full, sent=frozenset()), POLICY)
        assert not decision.send and "cap" in decision.reason


def test_a_lower_cap_stops_the_evening_after_the_morning() -> None:
    policy = replace(POLICY, daily_cap=1)
    assert not sends("evening", facts(at(21), sent=("morning",)), policy)


def test_a_cap_of_zero_sends_nothing() -> None:
    policy = replace(POLICY, daily_cap=0)
    assert not sends("morning", facts(at(7)), policy)


# -- the evening close ----------------------------------------------------------------------


def test_the_evening_close_has_a_two_hour_window() -> None:
    assert not sends("evening", facts(at(20, 59)))
    assert sends("evening", facts(at(21)))
    assert sends("evening", facts(at(22, 30)))  # a fixed digest, so quiet hours don't hold it
    assert not sends("evening", facts(at(23, 0)))
    assert not sends("evening", facts(at(0, 30)))


# -- the nudge ------------------------------------------------------------------------------


def test_the_nudge_window_runs_from_its_hour_to_the_evening_close() -> None:
    assert not sends("nudge", facts(at(12, 59)))
    assert sends("nudge", facts(at(13)))
    assert sends("nudge", facts(at(20, 59)))
    assert not sends("nudge", facts(at(21)))
    assert not sends("nudge", facts(at(19), sent=("evening",)))


def test_quiet_hours_hold_the_nudge_back() -> None:
    policy = replace(POLICY, nudge_at=time(6), quiet=Window(time(22), time(8)))
    decision = decide("nudge", facts(at(7)), policy)
    assert not decision.send and "quiet" in decision.reason
    assert sends("nudge", facts(at(8)), policy)  # deferred to the end of quiet hours


def test_no_nudge_while_he_is_in_the_chat() -> None:
    assert not sends("nudge", facts(at(14), last_inbound=at(13, 30)))
    assert sends("nudge", facts(at(14), last_inbound=at(12, 59)))


def test_one_nudge_a_day() -> None:
    assert not sends("nudge", facts(at(15), sent=("nudge",)))


# -- the nudge planner ----------------------------------------------------------------------

NOW = at(13)


def rec(
    item_id: int, kind: str, days_ago: int, response: str | None, snooze: int | None = None
) -> NudgeRecord:
    return NudgeRecord(
        item_id=item_id,
        kind=kind,  # type: ignore[arg-type]
        day=DAY - timedelta(days=days_ago),
        response=response,  # type: ignore[arg-type]
        snooze_until=DAY + timedelta(days=snooze) if snooze is not None else None,
    )


def old(item_id: int, touched_days: float = 3, **kwargs: Any) -> Item:
    """An open item last touched `touched_days` before NOW."""
    touched = NOW - timedelta(days=touched_days)
    return replace(make_item(item_id, **kwargs), created_at=touched, last_touched_at=touched)


def test_nothing_qualifies_on_a_quiet_list() -> None:
    assert plan_nudge([old(1)], [], DAY, NOW) is None


def test_a_deadline_tomorrow_qualifies() -> None:
    item = old(1, soft_deadline=DAY + timedelta(days=1), priority=2)
    pick = plan_nudge([item], [], DAY, NOW)
    assert pick is not None
    assert (pick.item.id, pick.kind, pick.reason) == (1, "deadline_tomorrow", "due tomorrow")


def test_a_due_or_overdue_item_is_a_follow_up() -> None:
    due = old(1, soft_deadline=DAY)
    late = old(2, soft_deadline=DAY - timedelta(days=3))
    first = plan_nudge([due], [], DAY, NOW)
    assert first is not None and first.reason == "due today"
    pick = plan_nudge([late], [], DAY, NOW)
    assert pick is not None and pick.kind == "follow_up"
    assert pick.reason == "overdue since Mon 7 Dec"


def test_a_forgotten_important_item_qualifies_after_a_week_untouched() -> None:
    stale = old(1, touched_days=10, priority=1, project_importance=5)  # P1: stale after 2 days
    pick = plan_nudge([stale], [], DAY, NOW)
    assert pick is not None and pick.kind == "forgotten"
    assert pick.reason == "untouched for 10 days, and it is P1"
    recent = old(2, touched_days=5, priority=1, project_importance=5)
    assert plan_nudge([recent], [], DAY, NOW) is None  # stale, but touched this week


def test_items_in_progress_done_or_touched_today_are_left_alone() -> None:
    tomorrow = DAY + timedelta(days=1)
    doing = old(1, soft_deadline=tomorrow, status="doing")
    done = old(2, soft_deadline=tomorrow, status="done")
    parked = old(3, soft_deadline=tomorrow, project_active=False)
    today = old(4, touched_days=0.1, soft_deadline=tomorrow)
    assert plan_nudge([doing, done, parked, today], [], DAY, NOW) is None


def test_never_the_same_item_twice_in_a_week() -> None:
    item = old(1, soft_deadline=DAY + timedelta(days=1))
    assert plan_nudge([item], [rec(1, "follow_up", 6, "ignored")], DAY, NOW) is None
    assert plan_nudge([item], [rec(1, "follow_up", 7, "ignored")], DAY, NOW) is not None


def test_a_snooze_holds_an_item_until_it_ends() -> None:
    item = old(1, soft_deadline=DAY)
    assert plan_nudge([item], [rec(1, "follow_up", 2, "snooze", snooze=1)], DAY, NOW) is None
    assert plan_nudge([item], [rec(1, "follow_up", 3, "snooze", snooze=0)], DAY, NOW) is not None


def test_the_strongest_candidate_wins() -> None:
    low = old(1, soft_deadline=DAY + timedelta(days=1), priority=4, project_importance=1)
    high = old(2, soft_deadline=DAY + timedelta(days=1), priority=1, project_importance=5)
    pick = plan_nudge([low, high], [], DAY, NOW)
    assert pick is not None and pick.item.id == 2
    again = plan_nudge([high, low], [], DAY, NOW)
    assert again == pick  # deterministic, whatever the order


def test_a_kind_ignored_twice_in_a_row_is_demoted() -> None:
    history = [rec(8, "deadline_tomorrow", 9, "ignored"), rec(9, "deadline_tomorrow", 8, "ignored")]
    assert demoted_kinds(history) == {"deadline_tomorrow"}
    assert demoted_kinds([*history, rec(10, "deadline_tomorrow", 1, "start")]) == set()
    assert demoted_kinds(history[:1]) == set()
    assert demoted_kinds([history[0], rec(9, "deadline_tomorrow", 8, "acted")]) == set()
    assert demoted_kinds([rec(8, "forgotten", 3, "ignored"), *history[1:]]) == set()


def test_a_demoted_kind_loses_to_a_weaker_item_of_another_kind() -> None:
    tomorrow = old(1, soft_deadline=DAY + timedelta(days=1), priority=1, project_importance=5)
    today = old(2, soft_deadline=DAY, priority=3, project_importance=3)
    history = [rec(8, "deadline_tomorrow", 9, "ignored"), rec(9, "deadline_tomorrow", 8, "ignored")]
    assert picked([tomorrow, today], []) == 1
    assert picked([tomorrow, today], history) == 2
    assert picked([tomorrow], history) == 1  # demoted, not silenced: alone it still goes


def picked(items: list[Item], history: list[NudgeRecord]) -> int | None:
    pick = plan_nudge(items, history, DAY, NOW)
    return pick.item.id if pick else None
