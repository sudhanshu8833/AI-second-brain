"""The day's plan: "what's on our table" on a fresh day. Pure and deterministic.

Three modes. Rest: today is one of the month's rolled rest days, so no work. Gentle: the
captain said they are low (a light mood), so one tiny win. Focus: an ordinary day, up to
WORK_TASKS work items drawn from at most MAX_WORK_AREAS of the work areas.

The Self & lifestyle habits are shown every day in every mode and never count against the
cap. Items with no area (inbox, life-admin) may take a work slot without using up an area.
Every choice carries its reasons, so "why these?" can be answered from the stored plan.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal

from second_brain.core.model import MOOD_ALLOWS, Area, Habit, Item, Mood
from second_brain.core.rank import Scored, explain, score_item

Mode = Literal["rest", "gentle", "focus"]

WORK_TASKS = 3
MAX_WORK_AREAS = 2
LIFESTYLE_EXTRAS = 1
TINY_WIN_MAX_MIN = 30
GENTLE_MOODS = frozenset({"light"})


@dataclass(frozen=True)
class Pick:
    scored: Scored
    reasons: list[str]

    @property
    def item(self) -> Item:
        return self.scored.item


@dataclass(frozen=True)
class DayPlan:
    mode: Mode
    habits: list[Habit]
    lifestyle: list[Pick]
    tasks: list[Pick]
    work_areas: list[str] = field(default_factory=list)
    held_back: list[str] = field(default_factory=list)
    why: list[str] = field(default_factory=list)

    def numbered(self) -> list[Item]:
        """The items in the order they are numbered in the reply."""
        return [p.item for p in self.lifestyle] + [p.item for p in self.tasks]

    def to_payload(self) -> dict[str, Any]:
        """What is stored for the day: ids, scores and reasons, not whole items."""

        def pick(p: Pick) -> dict[str, Any]:
            return {
                "item_id": p.item.id,
                "title": p.item.title,
                "area": p.item.area_slug,
                "score": round(p.scored.score, 3),
                "terms": {k: round(v, 3) for k, v in p.scored.terms.items()},
                "reasons": p.reasons,
            }

        return {
            "habits": [h.id for h in self.habits],
            "lifestyle": [pick(p) for p in self.lifestyle],
            "tasks": [pick(p) for p in self.tasks],
            "work_areas": self.work_areas,
            "held_back": self.held_back,
            "why": self.why,
        }


def _reasons(s: Scored, now: datetime, today: date) -> list[str]:
    item = s.item
    out: list[str] = []
    if item.status == "doing":
        out.append("in progress")
    if s.terms["week"]:
        out.append("on this week")
    out.extend(explain(item, now, today))
    if item.origin:
        out.append(f"from {item.origin}")
    return out


def _order(scored: list[Scored]) -> list[Scored]:
    return sorted(scored, key=lambda s: (-s.score, s.item.id))


def plan_day(
    *,
    items: Sequence[Item],
    habits: Sequence[Habit],
    habits_done: Collection[int],
    areas: Sequence[Area],
    mood: Mood | None,
    rest_day: bool,
    now: datetime,
    today: date,
    assigned_this_week: Collection[int] = (),
) -> DayPlan:
    open_habits = [h for h in habits if h.id not in habits_done]
    titles = {a.slug: a.title for a in areas}
    work_kinds = {a.slug for a in areas if a.kind == "work"}
    daily_kinds = {a.slug for a in areas if a.kind == "daily"}

    if rest_day:
        return DayPlan(
            mode="rest",
            habits=open_habits,
            lifestyle=[],
            tasks=[],
            why=["Today is one of this month's rest days, rolled at the start of the month."],
        )

    candidates = [
        i
        for i in items
        if i.status in ("table", "doing")
        and i.project_active
        and (mood is None or i.energy in MOOD_ALLOWS[mood.energy])
    ]
    scored = _order([score_item(i, now, today, None, assigned_this_week) for i in candidates])
    lifestyle_pool = [s for s in scored if s.item.area_slug in daily_kinds]
    work_pool = [s for s in scored if s.item.area_slug not in daily_kinds]

    if mood is not None and mood.energy in GENTLE_MOODS:
        tiny = next((s for s in scored if s.item.estimate_min <= TINY_WIN_MAX_MIN), None)
        return DayPlan(
            mode="gentle",
            habits=open_habits,
            lifestyle=[],
            tasks=[Pick(tiny, _reasons(tiny, now, today))] if tiny else [],
            why=[
                f"Mood is {mood.energy}, so a slow start: the daily habits and one tiny win "
                f"(at most {TINY_WIN_MAX_MIN} min)."
            ],
        )

    lifestyle = [Pick(s, _reasons(s, now, today)) for s in lifestyle_pool[:LIFESTYLE_EXTRAS]]
    tasks: list[Pick] = []
    chosen: list[str] = []
    for s in work_pool:
        if len(tasks) >= WORK_TASKS:
            break
        area = s.item.area_slug
        if area is not None and area in work_kinds and area not in chosen:
            if len(chosen) >= MAX_WORK_AREAS:
                continue
            chosen.append(area)
        tasks.append(Pick(s, _reasons(s, now, today)))

    held_back = sorted(
        {s.item.area_slug for s in work_pool if s.item.area_slug in work_kinds} - set(chosen),
        key=lambda slug: next(a.position for a in areas if a.slug == slug),
    )
    why: list[str] = []
    if chosen:
        why.append(
            "Work areas today: "
            + ", ".join(titles[a] for a in chosen)
            + " (where the highest-ranked work is)."
        )
    if held_back:
        why.append(
            "Held back: "
            + ", ".join(titles[a] for a in held_back)
            + f" (at most {MAX_WORK_AREAS} work areas a day)."
        )
    if mood is not None:
        why.append(f"Mood is {mood.energy}: only work that fits it.")
    return DayPlan(
        mode="focus",
        habits=open_habits,
        lifestyle=lifestyle,
        tasks=tasks,
        work_areas=chosen,
        held_back=held_back,
        why=why,
    )
