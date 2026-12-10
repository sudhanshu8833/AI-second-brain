"""Knowing him: reads the store and assembles the profile, the feelings summary and the week.

The pure rules live in core (profile.py, feelings.py, review.py); this module only gathers what
they need from the store. No Claude call happens here: the profile is built by code, and the
week's facts are handed to the brain, which words the Sunday review.
"""

from __future__ import annotations

import logging
from collections import Counter
from datetime import date, datetime, time, timedelta

from second_brain.core.feelings import FeelingSummary, summarize, summary_line
from second_brain.core.notes import note_tags
from second_brain.core.profile import WINDOW_DAYS, Profile, build_profile, render_profile
from second_brain.core.push import demoted_kinds
from second_brain.core.restdays import month_key
from second_brain.core.review import NOTES_SHOWN, WeekFacts
from second_brain.core.timeutil import iso_week, local_date
from second_brain.store.repo import Store

log = logging.getLogger(__name__)

# The feelings series is read this far back: the longest window shown plus the one before it.
FEELING_DAYS = 60
# Kinds of note the review names first.
_NOTE_ORDER = {"decision": 0, "idea": 1, "person": 2, "place": 3, "fact": 4, "feeling": 5}


def feeling_summary(store: Store, today: date, days: int) -> FeelingSummary:
    return summarize(store.feelings_since(today - timedelta(days=2 * days)), today, days)


def feeling_lines(store: Store, today: date) -> list[str]:
    """The feelings lines the voice sees in every brief: this week and this month."""
    series = store.feelings_since(today - timedelta(days=FEELING_DAYS))
    week = summarize(series, today, 7)
    month = summarize(series, today, 30)
    if week.empty and month.empty:
        return []
    lines = [summary_line(week, "How he felt, last 7 days")]
    if not month.empty and month != week:
        lines.append(summary_line(month, "Last 30 days"))
    return lines


def _local_start(day: date, store: Store) -> datetime:
    return datetime.combine(day, time(0), store.tz)


def refresh_profile(store: Store, now: datetime, *, force: bool = False) -> Profile:
    """The profile for this week: rebuilt in code when there is none yet for this ISO week (or
    when `force`, after he corrected it)."""
    today = local_date(now, store.tz)
    week = iso_week(today)
    latest = store.latest_profile()
    if latest is not None and latest[0] == week and not force:
        return Profile.from_json(latest[2])
    since = today - timedelta(days=WINDOW_DAYS - 1)
    habit_days = store.habit_days(since)
    feelings = feeling_summary(store, today, WINDOW_DAYS)
    profile = build_profile(
        today=today,
        tz=store.tz,
        notes=store.notes.active(),
        activity=store.project_activity(_local_start(since, store)),
        projects=store.projects(active_only=True),
        areas=store.areas(),
        habits=[(h.title, len(habit_days.get(h.id, set()))) for h in store.habits()],
        feelings=summary_line(feelings, "How he felt, last 4 weeks"),
        feelings_to_him=summary_line(feelings, "How you felt, last 4 weeks", to_him=True),
        pins=[text for _, text in store.profile_pins()],
    )
    text = render_profile(profile)
    store.save_profile(week, profile.to_json(), text, now)
    log.info("profile rebuilt for %s (%d notes)", week, profile.notes_total)
    return profile


def profile_text(store: Store) -> str | None:
    """The profile the voice reads: the latest one built."""
    latest = store.latest_profile()
    return latest[1] if latest else None


def week_facts(store: Store, start: date, now: datetime) -> WeekFacts:
    """The facts of the week starting Monday `start` (up to `now` if it is not over yet)."""
    end = start + timedelta(days=6)
    week_start, week_end = _local_start(start, store), _local_start(end + timedelta(days=1), store)
    cut = min(week_end, now + timedelta(seconds=1))
    titles = {a.slug: a.title for a in store.areas()}

    done = store.done_between(week_start, cut)
    by_area = Counter(titles.get(i.area_slug or "", "no area") for i in done)

    planned: list[int] = []
    planned_days = 0
    for n in range(7):
        plan = store.plan_for(start + timedelta(days=n))
        if plan is None:
            continue
        planned_days += 1
        for pick in [*plan.get("tasks", [])]:
            item_id = int(pick["item_id"])
            if item_id not in planned:
                planned.append(item_id)
    carried = [
        item
        for item in (store.get_item(i) for i in planned)
        if item is not None and item.status in ("table", "doing")
    ]

    months = {month_key(start), month_key(end)}
    rest = [d for m in sorted(months) for d in store.rest_days(m) if start <= d <= end]

    habit_days = store.habit_days(start)
    habits = [
        (h.title, len({d for d in habit_days.get(h.id, set()) if d <= end})) for h in store.habits()
    ]

    notes = store.notes.created_between(week_start, cut)
    tz = store.tz
    named = sorted(notes, key=lambda n: (_NOTE_ORDER.get(n.kind, 9), n.id))[:NOTES_SHOWN]

    history = store.nudge_history(start - timedelta(days=60))
    in_week = [r for r in history if start <= r.day <= end]
    nudges: Counter[str] = Counter(str(r.response or "open") for r in in_week)
    demoted = sorted(demoted_kinds(history)) if in_week else []

    next_first, next_last = end + timedelta(days=1), end + timedelta(days=7)
    today = local_date(now, tz)
    open_items = [i for i in store.open_items() if i.project_active]
    return WeekFacts(
        start=start,
        end=end,
        done=done,
        done_by_area=by_area.most_common(),
        carried=carried,
        planned_days=planned_days,
        rest_days=len(rest),
        habits=habits,
        feelings=summarize(store.feelings_since(start - timedelta(days=7)), end, 7),
        notes_by_kind=Counter(n.kind for n in notes),
        notes=[f"{n.text} ({note_tags(n)})" for n in named],
        nudges=nudges,
        demoted=list(demoted),
        coming=store.items_due_between(next_first, next_last),
        resurfacing=[
            f"{n.text} ({note_tags(n)})" for n in store.notes.resurfacing(next_first, next_last)
        ],
        open_total=len(open_items),
        overdue=sum(
            1 for i in open_items if i.soft_deadline is not None and i.soft_deadline < today
        ),
    )
