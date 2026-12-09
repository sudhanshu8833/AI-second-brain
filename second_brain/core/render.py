"""Reply text and button layouts. Numbers are rendered by code, never by the model."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from second_brain.core.model import MOOD_ALLOWS, Energy, Habit, Item, Mood
from second_brain.core.morning import DayPlan
from second_brain.core.rank import AskFilter, Scored, Slice, explain
from second_brain.core.timeutil import long_day


@dataclass(frozen=True)
class Button:
    label: str
    data: str


@dataclass(frozen=True)
class Reply:
    text: str
    buttons: list[list[Button]] = field(default_factory=list)


HELP_TEXT = """\
I hold your todos, projects and dreams and lay out the table. You pick; I never start anything.

Today: your first "what's on my table" of the day (or /today) gives the day's plan: the daily
  habits plus about 3 work tasks from at most 2 work areas. Some days are rest days.

Dump: just type it. "renew the SSL cert before friday, 20 min"
  Optional markers: #project @deep|light|admin|social ~30m|~2h !p1..!p4
Ask: "what's on my table", "30 min, low energy", "deep, 2h", "anything quick?",
  "what's on for <project>", "what's on in skills", "show inbox".
  Reply with a number to start it; "more" for the next 5.
Close: "done 41", "done the dentist thing", "done" (your current item).
  Also: "park 38", "drop 22", "defer 17 to next week", "undo" (last change, 10 min).
Mood: "mood: light", "I'm fried", or /mood. Lasts 3 hours.
Priorities: P1 now, P2 this week, P3 soon, P4 someday.

Areas: income, investments, self (daily), skills. Each holds projects.
/projects lists projects by area. To add or update, send /projects with one per line:
  slug | Title | importance 1-5 | keyword, keyword | area
/mood sets your energy with a tap. /help shows this."""

NOT_YET_TEXT = {
    "weekly": 'The weekly report is not built yet. For now: "what\'s on my table".',
    "assign": "Assigning items to the week is not built yet. Everything stays on the table.",
    "edit": "Editing by text is not built yet. Tap Edit under the item's filing message.",
    "search": 'Search is not built yet. "what\'s on my table" shows what is open.',
}

CHITCHAT_TEXT = (
    'I file things and lay out your table. Dump a task, ask "what\'s on my table", or /help.'
)


def fmt_minutes(minutes: int) -> str:
    if minutes < 60:
        return f"{minutes}m"
    hours, rest = divmod(minutes, 60)
    return f"{hours}h" if rest == 0 else f"{hours}h{rest:02d}"


def item_tags(item: Item, extra: list[str] | None = None) -> str:
    parts = [item.project_slug, item.energy, fmt_minutes(item.estimate_min), f"P{item.priority}"]
    parts.extend(extra or [])
    return " · ".join(parts)


def item_line(number: int, item: Item, reasons: list[str]) -> str:
    origin = [f"from {item.origin}"] if item.origin and f"from {item.origin}" not in reasons else []
    return f"{number}. #{item.id} {item.title} · {item_tags(item, [*reasons, *origin])}"


def filed_text(item: Item, low_confidence: bool, note: str | None = None) -> str:
    deadline = f" · by {long_day(item.soft_deadline)}" if item.soft_deadline else ""
    tags = f"{item.energy} · {fmt_minutes(item.estimate_min)} · P{item.priority}{deadline}"
    text = (
        f"Filed #{item.id} in {item.project_slug} (a guess) · {tags}. Which project?"
        if low_confidence
        else f"Filed #{item.id} in {item.project_slug} · {tags}"
    )
    return f"{text}\n{note}" if note else text


def filed_buttons(
    item_id: int, op: int, project_choices: list[tuple[int, str]]
) -> list[list[Button]]:
    rows: list[list[Button]] = []
    if project_choices:
        rows.append([Button(slug, f"proj:{item_id}:{pid}") for pid, slug in project_choices])
    rows.append([Button("Edit", f"edit:{item_id}"), Button("Undo", f"undo:{op}")])
    return rows


def mood_label(energy: Energy) -> str:
    """'Light/admin/social': the mood and what it lets through."""
    allowed = [e for e in ("deep", "light", "admin", "social") if e in MOOD_ALLOWS[energy]]
    ordered = [energy, *[e for e in allowed if e != energy]]
    if energy == "deep":
        return "Deep (anything)"
    return "/".join(ordered).capitalize()


def slice_header(flt: AskFilter, today: date, doing_n: int, open_n: int, fit_n: int) -> str:
    if flt.mood_energy is None and flt.minutes_available is None:
        scope = "".join(f" · {s}" for s in (flt.area_slug, flt.project_slug) if s)
        return (
            f"Table, {today.strftime('%a')} {today.day} {today.strftime('%b')}{scope}, "
            f"{doing_n} doing · {open_n} open"
        )
    parts: list[str] = []
    if flt.mood_energy is not None:
        parts.append(mood_label(flt.mood_energy))
    if flt.minutes_available is not None:
        parts.append(f"{flt.minutes_available} min")
    if flt.area_slug:
        parts.append(flt.area_slug)
    if flt.project_slug:
        parts.append(flt.project_slug)
    return f"{', '.join(parts)}. {fit_n} fit."


@dataclass(frozen=True)
class NumberedSlice:
    text: str
    numbered: list[Item]


def render_slice(
    sl: Slice,
    flt: AskFilter,
    now: datetime,
    today: date,
    doing_n: int,
    open_n: int,
    offset: int = 0,
) -> NumberedSlice:
    """The Ask reply. Returns the text and the items in number order, for numbered picking."""
    numbered: list[Item] = []
    lines: list[str] = []

    def add(item: Item) -> None:
        numbered.append(item)
        lines.append(" " + item_line(len(numbered), item, explain(item, now, today)))

    if offset:
        lines.append(f"More ({offset + 1}-{offset + len(sl.shown)} of {len(sl.ranked)})")
    else:
        lines.append(slice_header(flt, today, doing_n, open_n, len(sl.ranked)))
    if sl.doing:
        lines.append("")
        lines.append("Doing")
        for item in sl.doing:
            add(item)
    if sl.shown:
        lines.append("")
        lines.append("Up next (ranked)" if not offset else "Ranked")
        for s in sl.shown:
            add(s.item)
    if sl.quick_win is not None:
        lines.append("")
        lines.append("Quick win")
        add(sl.quick_win.item)
    if sl.stretch is not None:
        lines.append("")
        lines.append("Stretch (would overrun)")
        add(sl.stretch.item)
    if not sl.doing and not sl.shown and sl.quick_win is None and sl.stretch is None:
        lines.append("")
        lines.append(
            'Nothing fits. Try a longer window, another mood, or just "what\'s on my table".'
        )
    if numbered:
        hidden = ""
        if sl.hidden_energies and not offset:
            names = [e for e in ("deep", "light", "admin", "social") if e in sl.hidden_energies]
            hidden = f"Nothing {', '.join(names)} shown. "
        more = ', or "more"' if len(sl.ranked) > offset + len(sl.shown) else ""
        lines.append("")
        lines.append(f"{hidden}Reply with a number to start it{more}.")
    return NumberedSlice(text="\n".join(lines), numbered=numbered)


def surfaced_ids(sl: Slice) -> list[int]:
    """Items shown and not already in progress: these count as surfaced."""
    shown: list[Scored] = list(sl.shown)
    if sl.quick_win is not None:
        shown.append(sl.quick_win)
    if sl.stretch is not None:
        shown.append(sl.stretch)
    return [s.item.id for s in shown if s.item.status == "table"]


def mood_text(mood: Mood | None, tz_label: str) -> str:
    if mood is None:
        return "No mood set: everything is shown. Pick one:"
    return f"Mood: {mood.energy}{tz_label}. Change it:"


def mood_buttons() -> list[list[Button]]:
    return [[Button(e, f"mood:{e}") for e in ("deep", "light", "admin", "social")]]


def habit_buttons(habits: list[Habit]) -> list[list[Button]]:
    buttons = [Button(f"✓ {h.title}", f"habit:{h.id}") for h in habits]
    return [buttons[i : i + 2] for i in range(0, len(buttons), 2)]


def render_day(plan: DayPlan, now: datetime, today: date) -> NumberedSlice:
    """The day's plan. Plain and deterministic; numbered items can be picked like a slice."""
    numbered: list[Item] = []
    day = f"{today.strftime('%a')} {today.day} {today.strftime('%b')}"
    label = {"rest": "rest day", "gentle": "slow start", "focus": "focus"}[plan.mode]
    lines = [f"Today, {day} · {label}"]

    def add(item: Item, reasons: list[str]) -> None:
        numbered.append(item)
        lines.append(" " + item_line(len(numbered), item, reasons))

    if plan.mode == "rest":
        lines += ["", "No work today: it is one of your 3 rest days this month. Rest is the plan."]
    elif plan.mode == "gentle":
        lines += ["", "Low energy, so a slow start: the daily basics and one small win."]
    if plan.habits:
        lines += ["", "Daily" + (", only if you feel like it" if plan.mode == "rest" else "")]
        lines.extend(f" · {h.title}" for h in plan.habits)
    elif plan.mode != "rest":
        lines += ["", "Daily habits: all done today ✓"]
    if plan.lifestyle:
        lines += ["", "Self & lifestyle"]
        for p in plan.lifestyle:
            add(p.item, p.reasons)
    if plan.tasks:
        title = "One tiny win" if plan.mode == "gentle" else "Work"
        if plan.work_areas:
            title += f" · {', '.join(plan.work_areas)}"
        lines += ["", title]
        for p in plan.tasks:
            add(p.item, p.reasons)
    elif plan.mode == "focus":
        lines += ["", 'No open work. Dump something, or "what\'s on my table" for everything.']
    if plan.mode == "focus" and plan.why:
        lines += ["", "Why: " + " ".join(plan.why)]
    lines.append("")
    tail = "Reply with a number to start it. " if numbered else ""
    tail += "Tap a habit when it is done. " if plan.habits else ""
    tail += '"what\'s on my table" shows everything.'
    lines.append(tail)
    return NumberedSlice(text="\n".join(lines), numbered=numbered)
