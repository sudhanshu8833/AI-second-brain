"""The parse contract (plan section 4.4): one inbound message in, one ParsedMessage out.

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

from second_brain.core.model import (
    ENERGIES,
    ENERGY_SYNONYMS,
    PRIORITIES,
    Area,
    Mood,
    Project,
    round_estimate,
)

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
    "search",
    "undo",
    "help",
    "chitchat",
]
EnergyTag = Literal["deep", "light", "admin", "social"]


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


class ParsedMessage(BaseModel):
    intent: Intent
    # dump
    title: str | None = Field(default=None, description="Short imperative title for a dump")
    project_slug: str | None = Field(default=None, description="Best project slug for a dump")
    alternative_project_slugs: list[str] = Field(
        default_factory=list, description="Up to 2 other plausible project slugs, best first"
    )
    bucket_slug: str | None = Field(
        default=None, description="Set instead of a project when the dump is a dream or aspiration"
    )
    bucket_kind: Literal["aspiration", "dream"] | None = None
    energy: EnergyTag | None = None
    estimate_min: Literal[15, 30, 60, 120, 240] | None = None
    priority: Literal[1, 2, 3, 4] | None = None
    soft_deadline: date | None = None
    confidence: float = Field(default=1.0, description="0..1, confidence in the filing as a whole")
    # ask / mood
    minutes_available: int | None = None
    mood_energy: EnergyTag | None = None
    project_filter: str | None = None
    area_filter: str | None = None
    # start / close / park / drop / defer / edit
    item_refs: list[ItemRef] = Field(default_factory=list)
    edits: list[EditPair] = Field(default_factory=list)
    defer_to: date | None = None
    # assign
    assign_item_refs: list[ItemRef] = Field(default_factory=list)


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


class WireMessage(BaseModel):
    """ParsedMessage as Claude writes it. Unused fields are "", 0 or []."""

    intent: Intent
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
    minutes_available: int
    mood_energy: WireEnergy
    project_filter: str
    area_filter: str
    item_refs: list[WireItemRef]
    edits: list[WireEdit]
    defer_to: str
    assign_item_refs: list[WireItemRef]

    def to_parsed(self) -> ParsedMessage:
        """Map the sentinels to None and drop values the schema could not constrain."""
        return ParsedMessage(
            intent=self.intent,
            title=_text(self.title),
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
            minutes_available=self.minutes_available if self.minutes_available > 0 else None,
            mood_energy=self.mood_energy or None,
            project_filter=_slug(self.project_filter),
            area_filter=_slug(self.area_filter),
            item_refs=[ItemRef(kind=r.kind, value=r.value) for r in self.item_refs],
            edits=[EditPair(field=e.field, value=e.value) for e in self.edits],
            defer_to=_date(self.defer_to),
            assign_item_refs=[ItemRef(kind=r.kind, value=r.value) for r in self.assign_item_refs],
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
class ParseContext:
    """The volatile part of the prompt: goes in the user turn, never in the cached system prompt."""

    now: datetime
    mood: Mood | None = None
    last_slice: Sequence[SliceLine] = field(default_factory=tuple)
    current_item: SliceLine | None = None


@dataclass(frozen=True)
class ParseResult:
    parsed: ParsedMessage
    usage: dict[str, Any] | None


class Parser(Protocol):
    async def parse(self, text: str, system: str, user_turn: str) -> ParseResult: ...


_INTENTS = """\
- dump: a new thing to do, an idea, or a dream. Fill title, project_slug, energy, estimate_min,
  priority, soft_deadline, confidence, and alternative_project_slugs when unsure of the project.
  A dream or long-horizon aspiration ("someday: live in lisbon") sets bucket_slug (a new
  kebab-case slug, or an existing bucket's) and bucket_kind, and no project_slug.
- ask: what to do now. "what's on my table", "30 min, low energy", "deep work, 2 hours",
  "anything quick?" (minutes_available 15), "what's on for <project>" (project_filter),
  "what's on in skills" or "anything for investments?" (area_filter, an area slug),
  "show inbox" (project_filter "inbox"). Set mood_energy and minutes_available when stated.
- start: begin an item: "start 41", "pick 2", "doing the SSL one".
- close: an item is done: "done 41", "done the dentist thing", "done" alone (item_refs empty).
- park: put a started item back on the table: "park 38", "park".
- drop: never doing it: "drop 22".
- defer: push it later: "defer 17 to next week" (defer_to = that Monday), "defer 17 to the 20th".
- mood: a state with no request: "mood: light", "I'm fried", "feeling sharp".
- weekly, assign, edit, search: weekly report; naming this week's items; changing an item's
  fields by text ("41 is deep not admin"); finding items ("what did I say about the dentist").
- undo: revert the last change. help: how to use this. chitchat: anything else.
"""

_RULES = """\
Filing rules for a dump:
1. Explicit markers win and are handled by code: #project @energy ~2h !p1. Still fill the fields.
2. Project: match project keywords and titles, then pick among the active projects below.
   If nothing fits, use "inbox". Chores with no project go to "life-admin".
3. Energy from verbs and objects: write/design/debug/study lean deep; call/reply/ask/meet lean
   social; pay/book/renew/file/submit lean admin; sketch/read/tidy/try/review lean light.
4. Estimate: a bucket of 15, 30, 60, 120 or 240 minutes, rounded up; 30 if there is no clue.
5. Priority: 1 now/today/urgent or a deadline within 2 days; 2 "this week" or a deadline within
   the week; 4 "someday", "maybe", "idea"; otherwise null (the code applies 3).
6. Soft deadline: resolve any date phrase ("friday", "end of month", "before the 15th") to an
   ISO date in the captain's time zone, from the "now" line. "before friday" means friday.
7. confidence below 0.8 when the project is a guess between several, or the title is unclear.

Output: fill every field. A field that does not apply is "" (text), 0 (numbers) or [] (lists);
confidence is 1 when it does not apply.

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

    def project_line(p: Project) -> str:
        kw = f" (keywords: {', '.join(p.keywords)})" if p.keywords else ""
        return f"- {p.slug}: {p.title}{kw}"

    active = sorted((p for p in projects if p.status == "active"), key=lambda p: p.slug)
    groups: list[str] = []
    for area in areas:
        members = [project_line(p) for p in active if p.area_slug == area.slug]
        if members:
            groups.append(f"Area {area.slug} ({area.title}):\n" + "\n".join(members))
    known = {a.slug for a in areas}
    loose = [project_line(p) for p in active if p.area_slug not in known]
    if loose:
        groups.append(("No area:\n" if groups else "") + "\n".join(loose))
    project_lines = "\n".join(groups)
    bucket_lines = "\n".join(f"- {slug}: {title}" for slug, title in sorted(buckets)) or "- none"
    return (
        "You file and retrieve items for one person, the captain, who talks to you over "
        "Telegram. You never decide for them and never start anything on your own: you only "
        "classify each message into the output schema. Code does the ranking and "
        "the replies.\n\n"
        f"Intents:\n{_INTENTS}\n"
        f"Energy tags and what the captain says for each:\n{energy_lines}\n\n"
        f"Active projects by focus area (slug: title):\n{project_lines}\n\n"
        f"Buckets (dreams and aspirations):\n{bucket_lines}\n\n"
        f"{_RULES}"
    )


def build_user_turn(text: str, ctx: ParseContext, tz_name: str) -> str:
    """The volatile part, kept short: now, mood, the last list shown, then the message."""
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
    lines.append(f"message: {json.dumps(text, ensure_ascii=False)}")
    return "\n".join(lines)
