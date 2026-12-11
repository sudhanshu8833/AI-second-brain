"""Reply text and button layouts. Numbers are rendered by code, never by the model."""

from __future__ import annotations

import html
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from zoneinfo import ZoneInfo

from second_brain.core.model import MOOD_ALLOWS, Energy, Habit, Item, Mood
from second_brain.core.morning import DayPlan
from second_brain.core.notes import Note, note_tags
from second_brain.core.rank import AskFilter, Scored, Slice, explain
from second_brain.core.remind import SNOOZE_CHOICES, Reminder, fired_text
from second_brain.core.timeutil import long_day


@dataclass(frozen=True)
class Button:
    label: str
    data: str


@dataclass(frozen=True)
class Reply:
    """One message. `text` is plain and is what gets recorded; `html`, when set, is sent instead
    (the voice with the plain list folded underneath)."""

    text: str
    buttons: list[list[Button]] = field(default_factory=list)
    html: str | None = None


HELP_TEXT = """\
I'm your second brain. I keep your to-dos, projects and dreams, and every day I help you pick
the few that matter. I never change anything on my own.

I write first a few times a day at most: your plan in the morning, a short close in the
  evening, and now and then one nudge about something due or forgotten, with buttons. On
  Sundays, a review of your week. Change any of it by telling me: "morning note at 7:30",
  "quiet hours 11pm to 7am", "no more nudges", "at most 2 messages a day"; /settings shows
  them all.

Your day: "what's on my table" (or /today) walks you through today's plan: your daily habits
  plus about 3 tasks from at most 2 work areas. A few days a month are rest days.

Add things: just send them. "renew the passport before the 20th"
  Several at once? One per line. Optional markers: #project @deep|light|admin|social
  ~30m|~2h !p1..!p4. Filed something that wasn't a task? "that's not a task" takes it back
  (an older one by name: "#41 isn't a task").
Pick: reply with a number from a list; "more" shows the next 5. Or ask: "30 min, low energy",
  "deep, 2h", "anything quick?", "what's on in skills", "what's on for coinova", "show inbox".
Finish: "done 41", "done the dentist thing", or just "done".
  Also "park 38", "drop 22", "defer 17 to next week", "41 is deep, P1",
  and "undo" (your last change, within 10 minutes).
Remind me: "remind me at 6pm to call mom", or answer anything I bring up with "not now,
  remind me in 5 hours" ("tonight", "tomorrow morning" work too). The reminder has Done and
  "again later" buttons; "cancel that" calls one off, /reminders lists what is coming.
Remember: "remember that the forex licence costs 15 lakh", "note: Raj is the Bhopal broker".
  Each note gets an Undo. Ask later: "what do I know about Raj?", "where was that plot?".
Share things too: a contact (kept as a person), a location pin (a place), a photo of a card,
  whiteboard or receipt (I read it and keep what matters, plus a to-do if it asks for one), or
  a forwarded message (its gist, under who sent it). "idea: ..." keeps an idea; add "next week"
  to see it again.
Talk to me: "why these?", "how am I doing today?", "how was my week?", "what have I spent
  this month?", or just tell me how you're feeling. Low day? Say so, and we'll start slow.
What I know about you: /profile shows it; "/profile <a line>" corrects it in your words.
Mood: "I'm fried", "feeling sharp", or /mood. It lasts 3 hours and shapes what I show you.

Priorities: P1 now, P2 this week, P3 soon, P4 someday.
Areas: income, investments, self (daily), skills. /projects lists projects by area; to add or
  update, send /projects with one per line: slug | Title | importance 1-5 | keyword, kw | area"""

NOT_YET_TEXT = {
    "assign": "Planning the week isn't built yet, so everything stays on the table for now.",
}

# What talk gets when the bot runs without the brain (no voice configured).
CHITCHAT_TEXT = (
    'I keep your to-dos and plan your day. Send me a task, ask "what\'s on my table", or /help.'
)
# Talk, when the voice could not answer.
TALK_DOWN_TEXT = (
    "Sorry, I couldn't put a reply together just now (the AI didn't answer), so nothing changed. "
    'Try me again in a minute, or ask "what\'s on my table".'
)
TALK_BUDGET_TEXT = (
    "This month's AI budget is nearly used up, so I can't chat until the 1st. Filing, your "
    "plan and everything else still work."
)
# Under a plain plan when the voice was skipped because the budget is spent.
PLAIN_BUDGET_NOTE = "(This month's AI budget is nearly used up, so here's the plain list.)"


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


def noted_text(notes: list[Note]) -> str:
    """The receipt for notes kept: 'Noted: the forex licence costs 15 lakh (fact · forex)'."""
    if len(notes) == 1:
        return f"Noted: {notes[0].text} ({note_tags(notes[0])})"
    lines = [f"Noted {len(notes)} things:"]
    lines.extend(f"- {n.text} ({note_tags(n)})" for n in notes)
    return "\n".join(lines)


def intake_receipt(
    head: str | None, notes: list[Note], item: Item | None, extra: Sequence[str] = ()
) -> str:
    """The receipt for a contact, pin, photo or forward: what was saved, the notes kept, the
    follow-up filed, then any hint.

        Saved Raj Mehta as a person.
        Noted: Raj Mehta, broker at Acme Realty; phone +91 98765 43210 (person)
        To do: #12 Call Raj about the plot, in inbox · by Thu 17 Dec
    """
    lines = [f"{head}."] if head else []
    if notes:
        lines.append(noted_text(notes))
    if item is not None:
        due = f" · by {long_day(item.soft_deadline)}" if item.soft_deadline else ""
        lines.append(f"To do: #{item.id} {item.title}, in {item.project_slug}{due}")
    lines.extend(e for e in extra if e)
    return "\n".join(lines)


def recall_text(query: str, notes: list[str], items: list[str]) -> str:
    """What code found for a recall question: note lines, then matching items, or a clear miss.

    `notes` and `items` are already rendered lines.
    """
    if not notes and not items:
        return (
            f'I have nothing on "{query}" yet. Tell me "remember that ..." and I\'ll keep it.'
            if query
            else 'What should I look for? Ask like "what do I know about Raj?".'
        )
    out: list[str] = []
    if notes:
        out.append(f'Your notes on "{query}", best match first:' if query else "Your notes:")
        out.extend(f"- {line}" for line in notes)
    if items:
        if out:
            out.append("")
        out.append("On your list:")
        out.extend(f"- {line}" for line in items)
    return "\n".join(out)


def filed_buttons(
    item_id: int, op: int, project_choices: list[tuple[int, str]]
) -> list[list[Button]]:
    rows: list[list[Button]] = []
    if project_choices:
        rows.append([Button(slug, f"proj:{item_id}:{pid}") for pid, slug in project_choices])
    rows.append([Button("Edit", f"edit:{item_id}"), Button("Undo", f"undo:{op}")])
    return rows


@dataclass(frozen=True)
class Filed:
    """One line of a multi-task filing: an item, or a dream saved as a bucket."""

    item: Item | None = None
    guessed: bool = False
    bucket: str | None = None
    note: str | None = None


def filed_many_text(filed: list[Filed]) -> str:
    """'Filed 3:' and one line per item, guesses marked, in the order he sent them."""
    items = [f for f in filed if f.item is not None]
    lines = [f"Filed {len(items)}:" if items else "Nothing new filed."]
    for f in filed:
        if f.item is not None:
            item = f.item
            where = f"{item.project_slug} (a guess)" if f.guessed else item.project_slug
            deadline = f" · by {long_day(item.soft_deadline)}" if item.soft_deadline else ""
            lines.append(
                f"#{item.id} {item.title} · {where} · {item.energy} · "
                f"{fmt_minutes(item.estimate_min)} · P{item.priority}{deadline}"
            )
        elif f.bucket is not None:
            lines.append(f'Saved as a dream: bucket "{f.bucket}"')
        if f.note:
            lines.append(f"  {f.note}")
    if any(f.guessed for f in filed):
        lines.append("Tap Edit to fix a guess.")
    return "\n".join(lines)


def filed_many_buttons(filed: list[Filed], op: int) -> list[list[Button]]:
    edits = [Button(f"Edit #{f.item.id}", f"edit:{f.item.id}") for f in filed if f.item]
    rows = [edits[i : i + 3] for i in range(0, len(edits), 3)]
    if edits:
        many = len(edits) > 1
        if any(f.bucket is not None for f in filed):  # Undo takes back tasks; a dream stays
            label = "Undo the tasks" if many else "Undo the task"
        else:
            label = "Undo all" if many else "Undo"
        rows.append([Button(label, f"undo:{op}")])
    return rows


def voiced_reply(
    speech: str,
    plain: str | None = None,
    buttons: list[list[Button]] | None = None,
    *,
    fold: bool = True,
) -> Reply:
    """The voice on top, the plain list quoted underneath: folded (a morning's plan, there to
    check) or open (a list he asked to see)."""
    out = html.escape(speech, quote=False)
    if plain:
        tag = "blockquote expandable" if fold else "blockquote"
        out += f"\n\n<{tag}>{html.escape(plain, quote=False)}</blockquote>"
    text = f"{speech}\n\n{plain}" if plain else speech
    return Reply(text, buttons or [], html=out)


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
        scope = flt.project_slug or flt.area_slug
        if open_n == 0 and scope is None:
            lines.append("Your list is empty. Send me what's on your mind, one per line.")
        elif open_n == 0:
            lines.append(f"Nothing open in {scope} yet.")
        else:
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


def render_day(plan: DayPlan, now: datetime, today: date, open_n: int) -> NumberedSlice:
    """The day's plan. Plain and deterministic; numbered items can be picked like a slice.

    `open_n` counts everything open, so an empty list reads as empty, not as "nothing fits".
    """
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
        # Items with no area (inbox, life-admin) take a work slot too: name them with the areas.
        unfiled = sorted({p.item.project_slug for p in plan.tasks if p.item.area_slug is None})
        if plan.work_areas or unfiled:
            title += f" · {', '.join([*plan.work_areas, *unfiled])}"
        lines += ["", title]
        for p in plan.tasks:
            add(p.item, p.reasons)
    elif plan.mode != "rest" and open_n == 0:
        lines += ["", "Your list is empty. Send me what's on your mind, one per line."]
    elif plan.mode == "focus" and plan.lifestyle:
        lines += ["", "No work fits today."]
    elif plan.mode == "focus":
        lines += ["", "Nothing on your list fits today. Send me what's on your mind, one per line."]
    if plan.mode == "focus" and plan.why:
        lines += ["", "Why: " + " ".join(plan.why)]
    hints = ["Reply with a number to start it."] if numbered else []
    hints += ["Tap a habit when it is done."] if plan.habits else []
    hints += ['"what\'s on my table" shows everything.'] if open_n else []
    if hints:
        lines += ["", " ".join(hints)]
    return NumberedSlice(text="\n".join(lines), numbered=numbered)


def nudge_buttons(nudge_id: int) -> list[list[Button]]:
    """Under a nudge: act on it now, or put it off, or let it go."""
    return [
        [Button("Start", f"nudge:{nudge_id}:start"), Button("Done", f"nudge:{nudge_id}:done")],
        [
            Button("Snooze 3 days", f"nudge:{nudge_id}:snooze"),
            Button("Drop", f"nudge:{nudge_id}:drop"),
        ],
    ]


def reminder_buttons(reminder_id: int) -> list[list[Button]]:
    """Under a fired reminder: done, or again later by one tap."""
    later = [Button(f"Again {said}", f"rem:{reminder_id}:{key}") for key, said in SNOOZE_CHOICES]
    return [[Button("Done", f"rem:{reminder_id}:done"), later[0]], later[1:]]


def reminder_reply(reminder: Reminder, now: datetime, tz: ZoneInfo) -> Reply:
    """A reminder at its time, in plain words: code wrote it, no model call."""
    return Reply(fired_text(reminder, now, tz), reminder_buttons(reminder.id))


def nudge_text(item: Item, reason: str) -> str:
    """A nudge in plain words, for when the voice cannot speak."""
    return f"A nudge: #{item.id} {item.title} is {reason}. Worth a few minutes today?"


def evening_buttons(habits_open: list[Habit], words: list[str]) -> list[list[Button]]:
    """The open habits to tick, then the day's word."""
    return [
        *habit_buttons(habits_open),
        [Button(w.capitalize(), f"eve:{w}") for w in words],
    ]


def evening_text(done_titles: list[str], habits_open: list[Habit]) -> str:
    """The evening close in plain words, for when the voice cannot speak."""
    lines = ["Closing the day."]
    if done_titles:
        lines.append(f"Done today: {', '.join(done_titles)}.")
    else:
        lines.append("Nothing closed today, and that's allowed.")
    if habits_open:
        lines.append(f"Habits still open: {', '.join(h.title for h in habits_open)}.")
    lines.append("How was today, in a word?")
    return "\n".join(lines)
