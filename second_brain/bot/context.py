"""What the brain knows right now: the compact Snapshot handed to the voice before it speaks.

Selective on purpose, so every call stays small and cheap: today's plan with its reasons,
today's and yesterday's progress, the open list as counts plus the few items next in line,
overdue items, habit streaks, the month's spend, how he has felt lately, the last few messages,
and the handful of his notes that match the message being answered. Who he is (the weekly
profile) is not here: it changes once a week, so it sits in the cached system prompt. Never the
whole history. Every fact in it comes
from the store; the voice adds none.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from datetime import datetime, time, timedelta
from typing import Any

from second_brain.bot.knowing import feeling_lines
from second_brain.core.model import Item
from second_brain.core.notes import Note
from second_brain.core.parse import RecentLine
from second_brain.core.rank import AskFilter, compose_slice
from second_brain.core.restdays import month_key
from second_brain.core.timeutil import from_db, local_date
from second_brain.core.voice import PlanEntry, PlanView, Snapshot, SpendView
from second_brain.store.repo import Store, StoredMessage

RECENT_LIMIT = 8
RECENT_HOURS = 6
UP_NEXT = 4
OVERDUE_MAX = 4
STREAK_DAYS = 60
# His notes that match the message, at most this many, go into the brief.
NOTES_IN_BRIEF = 6


def recent_lines(
    store: Store, since: datetime, limit: int, before_id: int | None = None
) -> list[RecentLine]:
    """The last few messages as conversation lines: the captain's, and what the brain said."""
    return [_line(m) for m in store.recent_messages(since, limit, before_id)]


def _line(m: StoredMessage) -> RecentLine:
    if m.direction == "out":
        return RecentLine("you", m.at, m.text)
    text = m.text
    if text.startswith("tap:"):
        verb = text.split(":")[1] if ":" in text else "a button"
        text = f"(tapped a button: {verb})"
    return RecentLine("captain", m.at, text)


def plan_view(store: Store, now: datetime, live_ids: Collection[int]) -> PlanView | None:
    """Today's stored plan as it stands now: items re-read, so a closed one shows as done."""
    today = local_date(now, store.tz)
    stored = store.plan_for(today)
    if stored is None:
        return None
    titles = {a.slug: a.title for a in store.areas()}
    picks: list[dict[str, Any]] = [*stored.get("lifestyle", []), *stored.get("tasks", [])]
    entries: list[PlanEntry] = []
    for number, pick in enumerate(picks, start=1):
        item = store.get_item(int(pick["item_id"]))
        if item is not None:
            entries.append(PlanEntry(number, item, list(pick.get("reasons", []))))
    done = store.habits_done(today)
    shown = stored.get("shown_at")
    ids = [e.item.id for e in entries]
    return PlanView(
        mode=str(stored["mode"]),
        entries=entries,
        habits=[(h.title, h.id in done) for h in store.habits()],
        work_areas=[titles.get(a, a) for a in stored.get("work_areas", [])],
        held_back=[titles.get(a, a) for a in stored.get("held_back", [])],
        why=list(stored.get("why", [])),
        shown_at=from_db(shown).astimezone(store.tz)
        if shown and stored.get("shown", True)
        else None,
        numbers_live=bool(ids) and list(live_ids) == ids,
    )


def _streaks(store: Store, now: datetime) -> list[tuple[str, int]]:
    today = local_date(now, store.tz)
    days = store.habit_days(today - timedelta(days=STREAK_DAYS))
    out: list[tuple[str, int]] = []
    for habit in store.habits():
        done = days.get(habit.id, set())
        day = today if today in done else today - timedelta(days=1)
        run = 0
        while day in done:
            run += 1
            day -= timedelta(days=1)
        if run >= 2:
            out.append((habit.title, run))
    return out


def build_snapshot(
    store: Store,
    now: datetime,
    *,
    cap_usd: float,
    live_ids: Sequence[int] = (),
    before_id: int | None = None,
    message: str | None = None,
    notes: Sequence[Note] | None = None,
) -> Snapshot:
    """`notes` are the notes to show the voice; without them, the few that match `message`."""
    tz = store.tz
    local = now.astimezone(tz)
    today = local.date()
    day_start = datetime.combine(today, time(0), tz)
    titles = {a.slug: a.title for a in store.areas()}

    open_items = [i for i in store.open_items() if i.project_active]
    plan = plan_view(store, now, live_ids)
    in_plan = {e.item.id for e in plan.entries} if plan else set()
    ranked = compose_slice(
        open_items, now, today, AskFilter(), store.assigned_ids(store.week_of(now))
    ).ranked
    up_next = [s.item for s in ranked if s.item.id not in in_plan][:UP_NEXT]

    spread: dict[str, int] = {}
    for item in open_items:
        name = titles.get(item.area_slug or "", "no area")
        spread[name] = spread.get(name, 0) + 1
    order = [*titles.values(), "no area"]
    open_by_area = [(name, spread[name]) for name in order if name in spread]

    overdue = sorted(
        (i for i in open_items if i.soft_deadline is not None and i.soft_deadline < today),
        key=lambda i: (i.soft_deadline, i.id),
    )[:OVERDUE_MAX]

    month = month_key(today)
    by_purpose = store.month_spend_by_purpose(month)
    spend = SpendView(
        month=f"{local:%B %Y}",
        usd=sum(line.usd for line in by_purpose),
        cap=cap_usd,
        calls=sum(line.calls for line in by_purpose),
        by_purpose=[(line.purpose, line.calls, line.usd) for line in by_purpose],
    )

    if notes is None:
        notes = store.notes.recall(message, limit=NOTES_IN_BRIEF) if message else []

    return Snapshot(
        now=local,
        mood=store.current_mood(now),
        rest_day=store.is_rest_day(today),
        plan=plan,
        doing=[i for i in open_items if i.status == "doing"],
        done_today=store.done_between(day_start, now + timedelta(seconds=1)),
        done_yesterday=len(store.done_between(day_start - timedelta(days=1), day_start)),
        open_total=len(open_items),
        open_by_area=open_by_area,
        up_next=up_next,
        overdue=overdue,
        streaks=_streaks(store, now),
        spend=spend,
        recent=recent_lines(store, now - timedelta(hours=RECENT_HOURS), RECENT_LIMIT, before_id),
        area_titles=titles,
        notes=list(notes),
        feelings=feeling_lines(store, today),
    )


def items_line(items: Sequence[Item]) -> str:
    """'#1 Dump something' or '#4 A, #5 B and #6 C', for action lines."""
    names = [f'#{i.id} "{i.title}"' for i in items]
    if len(names) <= 1:
        return "".join(names)
    return ", ".join(names[:-1]) + " and " + names[-1]
