"""The parse contract: one inbound message in, one ParsedMessage out.

Every message is classified before anything is filed: one or more tasks to file (`dump`), one
or more things to remember (`note`), a question about what he told it before (`recall`), a
question or command about the table (`ask`, `start`, `undo`, `retract`, ...), a change to how
and when the bot writes first (`settings`), a reminder at a later time or a reminder put off
(`remind`, `unremind`), or the captain simply talking (`talk`). Talk is answered, never filed.

This module only defines the schema and builds the prompt. The Claude call and the recorded
fixtures live in `second_brain.bot.claude`, behind the `Parser` protocol.
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Any, Literal, Protocol, cast
from zoneinfo import ZoneInfo

from pydantic import BaseModel, Field

from second_brain.core.dials import Dial
from second_brain.core.model import (
    ENERGIES,
    ENERGY_SYNONYMS,
    PRIORITIES,
    Area,
    Mood,
    Project,
    round_estimate,
)
from second_brain.core.notes import NOTE_CHARS, NoteKind

Intent = Literal[
    "dump",
    "ask",
    "start",
    "close",
    "park",
    "drop",
    "defer",
    "mood",
    "weekly",
    "assign",
    "edit",
    "note",
    "recall",
    "settings",
    "remind",
    "unremind",
    "undo",
    "retract",
    "help",
    "talk",
]
EnergyTag = Literal["deep", "light", "admin", "social"]
# How the captain is struggling, when he says so: it picks the coach's opening.
Struggle = Literal["low", "stuck", "overwhelmed"]

# One message keeps at most this many notes.
MAX_NOTES = 10
# One message turns at most this many dials.
MAX_SETTINGS = 8
# One message files at most this many tasks (the receipt says so when it hits the cap); past
# it, a message is more likely a paste than a dump.
MAX_TASKS = 20
# Each line of the recent conversation shown to the parser is cut to this many characters.
RECENT_CHARS = 200


class ItemRef(BaseModel):
    """How the captain pointed at an item."""

    kind: Literal["id", "list_number", "title", "that"] = Field(
        description="id: '#41' or an item id; list_number: a number from the last list shown; "
        "title: words from the item's title; that: 'that', 'it', or the current item"
    )
    value: str = Field(description="The id or number as digits, the title words, or '' for that")


class EditPair(BaseModel):
    field: Literal["title", "project", "energy", "estimate", "priority", "deadline"]
    value: str


class TaskSpec(BaseModel):
    """One thing to file from a dump: a task, or a dream when `bucket_slug` is set."""

    title: str
    project_slug: str | None = None
    alternative_project_slugs: list[str] = Field(default_factory=list)
    bucket_slug: str | None = None
    bucket_kind: Literal["aspiration", "dream"] | None = None
    energy: EnergyTag | None = None
    estimate_min: Literal[15, 30, 60, 120, 240] | None = None
    priority: Literal[1, 2, 3, 4] | None = None
    soft_deadline: date | None = None
    confidence: float = 1.0


class NoteSpec(BaseModel):
    """One thing to remember from a note message: atomic, typed, in his words."""

    kind: NoteKind
    text: str
    project_slug: str | None = None
    person: str | None = None
    place: str | None = None
    resurface_on: date | None = None


class SettingSpec(BaseModel):
    """One dial he turns, with the value in his words; code parses and validates it."""

    dial: Dial
    value: str


class ParsedMessage(BaseModel):
    intent: Intent
    # dump: one entry per thing to file, in the captain's order
    tasks: list[TaskSpec] = Field(default_factory=list)
    # note: one entry per thing to remember, in his order
    notes: list[NoteSpec] = Field(default_factory=list)
    # recall: the words to search his notes for ("raj", "bhopal plot")
    query: str | None = None
    # settings: the dials he turns; empty when he asks what they are
    settings: list[SettingSpec] = Field(default_factory=list)
    # ask / mood
    minutes_available: int | None = None
    mood_energy: EnergyTag | None = None
    project_filter: str | None = None
    area_filter: str | None = None
    # any intent: the captain says he is low, stuck or overwhelmed
    struggle: Struggle | None = None
    # start / close / park / drop / defer / edit / retract
    item_refs: list[ItemRef] = Field(default_factory=list)
    edits: list[EditPair] = Field(default_factory=list)
    defer_to: date | None = None
    # assign
    assign_item_refs: list[ItemRef] = Field(default_factory=list)
    # remind / unremind: what to remind him of, and when, both in his words; code reads the time
    remind_what: str | None = None
    remind_when: str | None = None


# -- the wire schema -----------------------------------------------------------------------
#
# What is sent to the API as the structured-output format. The API compiles it into a grammar
# and rejects grammars that grow too large ("Schema is too complex"); every optional field and
# every nullable (anyOf) field multiplies that grammar. So the wire schema is flat, has no
# optional fields and no unions: "nothing" is "" for strings, 0 for numbers, [] for lists.
# `to_parsed` turns it into the ParsedMessage the rest of the code uses, validating in code.
# tests/test_parse.py pins this shape so it cannot silently grow back.

WireEnergy = Literal["", "deep", "light", "admin", "social"]


class WireItemRef(BaseModel):
    kind: Literal["id", "list_number", "title", "that"]
    value: str


class WireEdit(BaseModel):
    field: Literal["title", "project", "energy", "estimate", "priority", "deadline"]
    value: str


class WireTask(BaseModel):
    """TaskSpec as Claude writes it. Unused fields are "", 0 or []."""

    title: str
    project_slug: str
    alternative_project_slugs: list[str]
    bucket_slug: str
    bucket_kind: Literal["", "aspiration", "dream"]
    energy: WireEnergy
    estimate_min: int
    priority: int
    soft_deadline: str
    confidence: float

    def to_spec(self) -> TaskSpec | None:
        title = self.title.strip()
        if not title:
            return None
        return TaskSpec(
            title=title,
            project_slug=_slug(self.project_slug),
            alternative_project_slugs=[
                s for s in (_slug(a) for a in self.alternative_project_slugs[:2]) if s
            ],
            bucket_slug=_text(self.bucket_slug),
            bucket_kind=self.bucket_kind or None,
            energy=self.energy or None,
            estimate_min=_estimate(self.estimate_min),
            priority=_priority(self.priority),
            soft_deadline=_date(self.soft_deadline),
            confidence=max(0.0, min(1.0, self.confidence)),
        )


class WireNote(BaseModel):
    """NoteSpec as Claude writes it. Unused fields are ""."""

    kind: NoteKind
    text: str
    project_slug: str
    person: str
    place: str
    resurface_on: str

    def to_spec(self) -> NoteSpec | None:
        text = " ".join(self.text.split())
        if not text:
            return None
        return NoteSpec(
            kind=self.kind,
            text=text[:NOTE_CHARS],
            project_slug=_slug(self.project_slug),
            person=_text(self.person),
            place=_text(self.place),
            resurface_on=_date(self.resurface_on),
        )


class WireSetting(BaseModel):
    dial: Dial
    value: str


class WireMessage(BaseModel):
    """ParsedMessage as Claude writes it. Unused fields are "", 0 or []."""

    intent: Intent
    tasks: list[WireTask]
    notes: list[WireNote]
    query: str
    settings: list[WireSetting]
    minutes_available: int
    mood_energy: WireEnergy
    project_filter: str
    area_filter: str
    struggle: Literal["", "low", "stuck", "overwhelmed"]
    item_refs: list[WireItemRef]
    edits: list[WireEdit]
    defer_to: str
    assign_item_refs: list[WireItemRef]
    remind_what: str
    remind_when: str

    def to_parsed(self) -> ParsedMessage:
        """Map the sentinels to None and drop values the schema could not constrain.

        A dump with nothing nameable in it is talk: there is nothing to file. So is a note with
        nothing to keep.
        """
        tasks = [t for t in (w.to_spec() for w in self.tasks[:MAX_TASKS]) if t is not None]
        notes = [n for n in (w.to_spec() for w in self.notes[:MAX_NOTES]) if n is not None]
        intent: Intent = self.intent
        if (intent == "dump" and not tasks) or (intent == "note" and not notes):
            intent = "talk"
        reminding = intent in ("remind", "unremind")
        return ParsedMessage(
            intent=intent,
            tasks=tasks if intent == "dump" else [],
            notes=notes if intent == "note" else [],
            query=_text(self.query) if intent == "recall" else None,
            settings=[
                SettingSpec(dial=w.dial, value=w.value.strip())
                for w in self.settings[:MAX_SETTINGS]
                if w.value.strip()
            ]
            if intent == "settings"
            else [],
            minutes_available=self.minutes_available if self.minutes_available > 0 else None,
            mood_energy=self.mood_energy or None,
            project_filter=_slug(self.project_filter),
            area_filter=_slug(self.area_filter),
            struggle=self.struggle or None,
            item_refs=[ItemRef(kind=r.kind, value=r.value) for r in self.item_refs],
            edits=[EditPair(field=e.field, value=e.value) for e in self.edits],
            defer_to=_date(self.defer_to),
            assign_item_refs=[ItemRef(kind=r.kind, value=r.value) for r in self.assign_item_refs],
            remind_what=_text(" ".join(self.remind_what.split())) if reminding else None,
            remind_when=_text(" ".join(self.remind_when.split())) if reminding else None,
        )


def _text(value: str) -> str | None:
    return value.strip() or None


def _slug(value: str) -> str | None:
    return value.strip().lower().lstrip("#") or None


def _estimate(minutes: int) -> Literal[15, 30, 60, 120, 240] | None:
    if minutes <= 0:
        return None
    rounded = round_estimate(minutes)
    return cast(Literal[15, 30, 60, 120, 240], rounded)


def _priority(value: int) -> Literal[1, 2, 3, 4] | None:
    return cast(Literal[1, 2, 3, 4], value) if value in PRIORITIES else None


def _date(value: str) -> date | None:
    try:
        return date.fromisoformat(value.strip()) if value.strip() else None
    except ValueError:
        return None


@dataclass(frozen=True)
class SliceLine:
    number: int
    item_id: int
    title: str


@dataclass(frozen=True)
class RecentLine:
    """One message of the conversation so far, as the parser and the voice see it."""

    who: Literal["captain", "you"]
    at: datetime
    text: str


@dataclass(frozen=True)
class ParseContext:
    """The volatile part of the prompt: goes in the user turn, never in the cached system prompt."""

    now: datetime
    mood: Mood | None = None
    last_slice: Sequence[SliceLine] = field(default_factory=tuple)
    current_item: SliceLine | None = None
    recent: Sequence[RecentLine] = field(default_factory=tuple)
    # What the bot last sent him, when it is older than `recent` reaches: a reply hours later
    # ("not now, remind me tonight") still knows what it answers.
    last_sent: RecentLine | None = None


@dataclass(frozen=True)
class ParseResult:
    parsed: ParsedMessage
    usage: dict[str, Any] | None


class Parser(Protocol):
    async def parse(self, text: str, system: str, user_turn: str) -> ParseResult: ...


_INTENTS = """\
- dump: one or more concrete things he needs to do or remember, or a dream. Put each one in
  `tasks` (title, project_slug, energy, estimate_min, priority, soft_deadline, confidence, and
  alternative_project_slugs when unsure of the project). Several things in one message, one per
  line or joined by commas, "and" or "also", are several tasks, in his order.
  A dream or long-horizon aspiration ("someday: live in lisbon") sets bucket_slug (a new
  kebab-case slug, or an existing bucket's) and bucket_kind, and no project_slug.
  NOT a dump: talk about adding tasks that names none ("dump a few tasks", "dump something",
  "let me add some stuff", "I have a few things for you", "add a task"), and your own words
  echoed back to you. Those are talk.
- ask: what to do now. "what's on my table", "what are the tasks remaining?", "30 min, low
  energy", "deep work, 2 hours", "anything quick?" (minutes_available 15), "what's on for
  <project>" (project_filter), "what's on in skills" or "anything for investments?"
  (area_filter, an area slug), "show inbox" (project_filter "inbox"), "what's next?".
  Set minutes_available when he gives a time window.
- start: begin an item: "start 41", "pick 2", "doing the SSL one".
- close: an item is done: "done 41", "done the dentist thing", "done" alone (item_refs empty).
- park: put a started item back on the table: "park 38", "park".
- drop: never doing it: "drop 22".
- defer: push it later: "defer 17 to next week" (defer_to = that Monday), "defer 17 to the 20th".
- mood: how he feels or his energy, with no request: "mood: light", "I'm fried", "feeling sharp".
- undo: revert the last change: "undo", "undo that", "oops, revert that".
- retract: he says something he sent should not have been filed: "this is not a task", "that
  was just a message", "don't file that", "I was just talking". item_refs only when he names
  the item ("#7 isn't a task"); otherwise empty, meaning the last thing filed.
- help: how to use the bot: "how does this work", "what can you do", "commands?". Asking for
  help with how he feels ("I'm low, help me") is not help: it is mood or talk, with a struggle.
- talk: him talking to you rather than filing or commanding: greetings, thanks, reactions,
  questions ("what does it mean?", "why these?", "what's my state?", "what have I spent this
  month?", "2+2?"), feelings and venting, and talk about adding tasks.
- note: something to know, not to do, that he wants kept: a fact, a person, a place, an idea,
  a decision or a feeling. "remember that the forex licence costs 15 lakh", "note: Raj is the
  broker for the Bhopal plot, sharp but slow to reply", "idea: a reel on lock-free queues",
  "decided to park the bar until March", "the plot is on Kolar road, near the petrol pump",
  "I'm dreading the Mercor interview, remember that". Put each thing in `notes`.
- recall: he asks what he told you before, or to find something: "what do I know about Raj?",
  "where was that plot?", "what did I decide about the bar?", "what did I say about the
  dentist?", "any ideas for content?". Set `query` to the few words to search for, his names
  and nouns ("raj", "plot", "bar decide", "dentist", "content ideas"), and project_filter when
  he names a project.
- settings: he changes how or when you write to him first, or asks what that is set to:
  "send the morning note at 7:30", "evening close at 9:30pm", "quiet hours 11pm to 7am",
  "no more nudges", "nudges back on", "at most 2 messages a day", "sunday review at 7pm",
  "skip the sunday review", "morning back to the default", "what are my settings?". One entry
  in `settings` per dial he turns: dial is one of morning_at (the morning note), evening_at
  (the evening close), nudge_at (when the daily nudge window opens), review_at (the Sunday
  review's time), quiet_hours (no nudge in this window), nudges (the daily nudge on or off),
  review (the Sunday review on or off), daily_cap (most unasked messages a day). value is his
  value: a time ("07:30", "21:30"), a window ("23:00-07:00"), "on" or "off", a number, or
  "default" to go back to the usual. settings is [] when he only asks what they are.
- remind: he wants to be reminded of something at a later moment, or puts off something you
  reminded him of or brought up: "remind me in 5 hours", "not now, remind me tonight", "snooze
  30 min", "later, at 6pm", "ask me again tomorrow morning", "remind me at 6 to call mom",
  "remind me again in an hour". remind_when: his time words, as he said them ("in 5 hours",
  "tonight", "at 6", "tomorrow morning", "later"); "" when he gives none. remind_what: the
  thing to remind him of, a short phrase in his words ("do 10K steps", "call mom"). When he
  puts off something you sent him (a nudge, a habit, a reminder), it is the thing that message
  was about, from the recent conversation; "" when you cannot tell.
- unremind: he cancels a reminder or says he no longer needs one: "cancel that reminder",
  "don't remind me", "no need to remind me about the call", "cancel the 6pm one".
  remind_what: words naming which reminder, else "".
- weekly, assign, edit: weekly report ("how was my week?"); naming this week's items; changing
  an item's fields by text ("41 is deep not admin").

Task or talk: a concrete thing he could do or must remember is a dump; talk about the
conversation, about you, or about himself is talk. Use the recent conversation to tell: a reply
to your question or a reaction to your last message is talk, not a new task. That holds when his
answer names something on his plate: asked what is weighing on him, "the proposal mostly, it's
due friday and I haven't started" is talk. When you invited him to send tasks, what he sends is a
dump, and a new thing he asks you to note ("oh and remind me to call mom") is a dump anywhere.

Task or reminder: a thing to do with a moment to be reminded at, a delay or a time of day ("remind
me at 6 to call mom", "remind me tomorrow morning to pay rent", "ping me in 2 hours about the
draft"), is remind. With no moment ("remind me to call mom") or only a deadline ("remind me to
renew the passport before friday") it is a dump. "done" or "did it" after a reminder is close.

Task or note: something to do ("remember to call mom", "remind me to renew the passport") is a
dump; something to know ("remember that mom's flight lands at 6", "Raj's number is with
Priya") is a note. A message he tells you to keep is a note even when it sounds like talk.
Him just telling you how he feels, with no ask to keep it, is talk or mood, not a note.
"""

_RULES = """\
Filing rules for each task in a dump:
1. Explicit markers win and are handled by code: #project @energy ~2h !p1. Still fill the fields.
2. Project: match project keywords and titles, then pick among the active projects below.
   If nothing fits, use "inbox". Chores with no project go to "life-admin".
3. Energy from verbs and objects: write/design/debug/study lean deep; call/reply/ask/meet lean
   social; pay/book/renew/file/submit lean admin; sketch/read/tidy/try/review lean light.
4. Estimate: a bucket of 15, 30, 60, 120 or 240 minutes, rounded up; 30 if there is no clue.
5. Priority: 1 now/today/urgent or a deadline within 2 days; 2 "this week" or a deadline within
   the week; 4 "someday", "maybe", "idea"; otherwise 0 (the code applies 3).
6. Soft deadline: resolve any date phrase ("friday", "end of month", "before the 15th") to an
   ISO date in the captain's time zone, from the "now" line. "before friday" means friday.
7. Title: a short imperative in his words ("Renew passport"), never the whole message.
8. confidence is about the project only: below 0.8 when it is a guess between several, or when
   nothing clearly fits and it goes to the inbox. A project he names in the line by its title
   ("(forex)", "the agency proposal") is sure, 1, however short the title and whatever other
   project's keyword appears.

Writing each note in a note message:
1. One thing per note. Several facts in one message are several notes, in his order.
2. text: the thing itself in his words, short and complete enough to make sense alone months
   later ("Raj is the broker for the Bhopal plot; sharp but slow to reply"). Never "he said".
3. kind: person (who someone is to him), place (where something is), idea (something he might
   do or make), fact (a number, a detail, a rule), decision (what he settled on), feeling (how
   something sits with him).
4. project_slug when it is clearly about one of the active projects, else "". person: the
   person it is about, as he names them, else "". place: the place it is about, else "".
5. resurface_on: an ISO date when he says when to see it again ("next week" = that Monday),
   else "".

Mood, in any intent: set mood_energy when he states his energy or clearly implies it ("slept 4
hours" or "ugh, wrecked" is light; "feeling sharp" or "fresh today" is deep).

Struggle, in any intent: "low" when he says he feels low, down, sad or drained; "stuck" when he
is wasting time, procrastinating or can't start; "overwhelmed" when there is too much at once or
he is anxious about it. Tiredness or a bad night alone ("slept 4 hours, what's on?", "30 min, low
energy") is a light mood_energy, not a struggle. Otherwise "".

Output: fill every field. A field that does not apply is "" (text), 0 (numbers) or [] (lists);
tasks is [] unless the intent is dump; notes is [] unless the intent is note; query is ""
unless the intent is recall; settings is [] unless the intent is settings; remind_what and
remind_when are "" unless the intent is remind or unremind; confidence is 1 when it does not
apply.

Item references: "#41" or a bare number larger than the last list is an id; a number that
matches the last list shown is a list_number; words are a title; "that"/"it" is that.
Moods: map what the captain says to one of the four tags using the synonyms above.
"""


def build_system_prompt(
    projects: Sequence[Project],
    buckets: Sequence[tuple[str, str]],
    areas: Sequence[Area] = (),
) -> str:
    """The stable, cached prefix. It changes only when projects, buckets or areas change.

    Today's date and anything per-message stay out of here so the cache keeps hitting.
    """
    energy_lines = "\n".join(f"- {tag}: {', '.join(ENERGY_SYNONYMS[tag])}" for tag in ENERGIES)
    bucket_lines = "\n".join(f"- {slug}: {title}" for slug, title in sorted(buckets)) or "- none"
    return (
        "You read each message the captain sends to his second brain over Telegram and classify "
        "it into the output schema. You never reply to him and never decide anything for him: "
        "code acts on your reading, and another voice writes the replies. First decide what "
        "kind of message it is: one or more tasks to file, things to remember, a question "
        "about what he told you before, a question or command, or him talking to you. Never "
        "file talk as a task.\n\n"
        f"Intents:\n{_INTENTS}\n"
        f"Energy tags and what the captain says for each:\n{energy_lines}\n\n"
        f"Active projects by focus area (slug: title):\n{project_lines(projects, areas)}\n\n"
        f"Buckets (dreams and aspirations):\n{bucket_lines}\n\n"
        f"{_RULES}"
    )


def project_lines(projects: Sequence[Project], areas: Sequence[Area]) -> str:
    """Active projects grouped under their focus areas, then the ones with no area."""

    def line(p: Project) -> str:
        kw = f" (keywords: {', '.join(p.keywords)})" if p.keywords else ""
        return f"- {p.slug}: {p.title}{kw}"

    active = sorted((p for p in projects if p.status == "active"), key=lambda p: p.slug)
    groups: list[str] = []
    for area in areas:
        members = [line(p) for p in active if p.area_slug == area.slug]
        if members:
            groups.append(f"Area {area.slug} ({area.title}):\n" + "\n".join(members))
    known = {a.slug for a in areas}
    loose = [line(p) for p in active if p.area_slug not in known]
    if loose:
        groups.append(("No area:\n" if groups else "") + "\n".join(loose))
    return "\n".join(groups)


def clip(text: str, limit: int) -> str:
    """One line, at most `limit` characters, cut on a word with an ellipsis."""
    flat = " ".join(text.split())
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1].rsplit(" ", 1)[0] or flat[: limit - 1]
    return cut + "…"


def build_user_turn(text: str, ctx: ParseContext, tz_name: str) -> str:
    """The volatile part, kept short: now, mood, the last list, recent talk, then the message."""
    local = ctx.now.astimezone(ZoneInfo(tz_name))
    lines = [f"now: {local.isoformat(timespec='minutes')} {local.strftime('%A')}"]
    if ctx.mood is not None:
        mood = f"mood: {ctx.mood.energy}"
        if ctx.mood.minutes_available is not None:
            mood += f", {ctx.mood.minutes_available} min"
        lines.append(mood)
    if ctx.current_item is not None:
        lines.append(f"current item: #{ctx.current_item.item_id} {ctx.current_item.title}")
    if ctx.last_slice:
        lines.append("last list shown:")
        lines.extend(f"  {s.number}. #{s.item_id} {s.title}" for s in ctx.last_slice)
    if ctx.last_sent is not None:
        sent_at = ctx.last_sent.at.astimezone(ZoneInfo(tz_name))
        said = json.dumps(clip(ctx.last_sent.text, RECENT_CHARS), ensure_ascii=False)
        lines.append(f"your last message to him, at {sent_at:%H:%M}: {said}")
    if ctx.recent:
        lines.append("recent conversation, oldest first (you = the second brain):")
        lines.extend(
            f"  {r.who}: {json.dumps(clip(r.text, RECENT_CHARS), ensure_ascii=False)}"
            for r in ctx.recent
        )
    lines.append(f"message: {json.dumps(text, ensure_ascii=False)}")
    return "\n".join(lines)
