"""The Sunday review: the week's facts, assembled by code, for the deep model to reflect on. Pure.

Code gathers the week (Monday to Sunday, local): what got done and where, what was planned and
carried over, the habits, how he felt, what he kept as notes, the nudges and what became of
them, and what is coming next week. The deep model only reflects on these facts in words, with
his profile in its system prompt; when it cannot speak, `review_text` goes out instead.
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import date, timedelta

from second_brain.core.feelings import FeelingSummary, summary_line
from second_brain.core.model import Item
from second_brain.core.push import REVIEW_WEEKDAY
from second_brain.core.timeutil import long_day

DONE_SHOWN = 8
CARRIED_SHOWN = 5
COMING_SHOWN = 6
NOTES_SHOWN = 6
NUDGE_WORDS = {
    "start": "started",
    "done": "done",
    "acted": "acted on",
    "snooze": "snoozed",
    "drop": "dropped",
    "ignored": "let pass",
}
NUDGE_KIND_WORDS = {
    "follow_up": "due or overdue items",
    "deadline_tomorrow": "deadlines tomorrow",
    "forgotten": "forgotten items",
}


def review_week(today: date) -> date:
    """The Monday of the week the review covers: this week on Sunday, last week otherwise
    (a review caught up on Monday covers the week that just ended)."""
    days_back = (today.weekday() - REVIEW_WEEKDAY) % 7
    sunday = today - timedelta(days=days_back)
    return sunday - timedelta(days=6)


@dataclass(frozen=True)
class WeekFacts:
    start: date  # Monday
    end: date  # Sunday
    done: list[Item] = field(default_factory=list)
    done_by_area: list[tuple[str, int]] = field(default_factory=list)
    carried: list[Item] = field(default_factory=list)  # planned this week, still open
    planned_days: int = 0
    rest_days: int = 0
    habits: list[tuple[str, int]] = field(default_factory=list)  # (habit, days done)
    feelings: FeelingSummary | None = None
    notes_by_kind: Counter[str] = field(default_factory=Counter)
    notes: list[str] = field(default_factory=list)  # the week's notes worth naming
    nudges: Counter[str] = field(default_factory=Counter)  # response -> count
    demoted: list[str] = field(default_factory=list)  # nudge kinds now quieter
    coming: list[Item] = field(default_factory=list)  # due next week
    resurfacing: list[str] = field(default_factory=list)  # notes he asked to see next week
    open_total: int = 0
    overdue: int = 0


def _range(f: WeekFacts) -> str:
    return f"{long_day(f.start)} to {long_day(f.end)}"


def facts_lines(f: WeekFacts) -> list[str]:
    """The review's context for the voice: facts only, one per line."""
    lines = [f"The week: {_range(f)}."]
    if f.done:
        where = ", ".join(f"{a} {n}" for a, n in f.done_by_area)
        lines.append(f"Done this week: {len(f.done)} ({where}).")
        lines.extend(f"  - {i.title} ({i.project_slug})" for i in f.done[:DONE_SHOWN])
        if len(f.done) > DONE_SHOWN:
            lines.append(f"  - and {len(f.done) - DONE_SHOWN} more")
    else:
        lines.append("Done this week: nothing closed.")
    lines.append(
        f"Days he had a plan: {f.planned_days} of 7"
        + (f"; rest days this week: {f.rest_days}" if f.rest_days else "")
        + "."
    )
    if f.carried:
        lines.append("Planned this week and still open (carried into next week):")
        lines.extend(f"  - {i.title} ({i.project_slug})" for i in f.carried[:CARRIED_SHOWN])
    if f.habits:
        lines.append(
            "Daily habits this week: " + ", ".join(f"{h} {d} of 7 days" for h, d in f.habits) + "."
        )
    if f.feelings is not None:
        lines.append(summary_line(f.feelings, "How he felt this week"))
    if f.notes_by_kind:
        kinds = ", ".join(f"{k} {n}" for k, n in sorted(f.notes_by_kind.items()))
        lines.append(f"Notes he kept this week: {sum(f.notes_by_kind.values())} ({kinds}).")
        lines.extend(f"  - {n}" for n in f.notes[:NOTES_SHOWN])
    if f.nudges:
        said = ", ".join(f"{NUDGE_WORDS.get(r, r)} {n}" for r, n in f.nudges.most_common())
        lines.append(f"Nudges this week: {sum(f.nudges.values())} ({said}).")
    if f.demoted:
        quieter = ", ".join(NUDGE_KIND_WORDS.get(k, k) for k in f.demoted)
        lines.append(
            f"Nudges about {quieter} were let pass twice running, so code made them quieter."
        )
    if f.coming:
        lines.append("Due next week:")
        lines.extend(
            f"  - {i.title} ({i.project_slug}), {long_day(i.soft_deadline)}"
            for i in f.coming[:COMING_SHOWN]
            if i.soft_deadline is not None
        )
    if f.resurfacing:
        lines.append("Notes he asked to see again next week:")
        lines.extend(f"  - {n}" for n in f.resurfacing)
    lines.append(f"Open items now: {f.open_total}, {f.overdue} overdue.")
    return lines


def review_text(f: WeekFacts) -> str:
    """The review in plain words, for when the voice cannot speak (and for "how was my week")."""
    lines = [f"Your week, {_range(f)}."]
    if f.done:
        named = ", ".join(i.title for i in f.done[:5])
        more = f" and {len(f.done) - 5} more" if len(f.done) > 5 else ""
        lines.append(f"Done: {len(f.done)} ({named}{more}).")
    else:
        lines.append("Nothing closed this week, and that's allowed.")
    if f.carried:
        lines.append("Carried over: " + ", ".join(i.title for i in f.carried[:CARRIED_SHOWN]) + ".")
    if f.habits:
        lines.append("Habits: " + ", ".join(f"{h} {d}/7" for h, d in f.habits) + ".")
    if f.feelings is not None and not f.feelings.empty:
        if f.feelings.words:
            lines.append(
                "Your evening words: "
                + ", ".join(f"{w} {n}" for w, n in f.feelings.words.most_common())
                + "."
            )
        if f.feelings.trend in ("lighter", "heavier"):
            lines.append(f"The week felt {f.feelings.trend} than the one before.")
    if f.notes_by_kind:
        lines.append(f"You kept {sum(f.notes_by_kind.values())} notes.")
    if f.demoted:
        quieter = ", ".join(NUDGE_KIND_WORDS.get(k, k) for k in f.demoted)
        lines.append(f"Nudges about {quieter} went unanswered, so they're quieter now.")
    if f.coming:
        due = ", ".join(
            f"{i.title} ({long_day(i.soft_deadline)})"
            for i in f.coming[:COMING_SHOWN]
            if i.soft_deadline is not None
        )
        lines.append(f"Next week: {due}.")
    lines.append("What matters most next week?")
    return "\n".join(lines)
