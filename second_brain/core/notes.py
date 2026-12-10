"""Memory notes: the small typed things the captain asked the brain to keep, and recall terms.

A note is atomic (one fact per note) and typed: a person, a place, an idea, a fact, a decision
or a feeling. Code stores and searches notes (`second_brain.store.notes.Notes`); Claude only
reads which note a message carries and, later, puts what code found into words.

Pure: the dataclass, the kinds, how a question becomes full-text search terms, and how a note
reads in a reply or a brief.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime, tzinfo
from typing import Any, Literal

from second_brain.core.timeutil import long_day

NoteKind = Literal["person", "place", "idea", "fact", "decision", "feeling"]
NOTE_KINDS: tuple[NoteKind, ...] = ("person", "place", "idea", "fact", "decision", "feeling")
# How a note reached the brain. 'chat' is a typed or spoken message; the intake ships add theirs.
NoteSource = Literal["chat", "contact", "location", "photo", "forward", "document"]

# A note longer than this is cut on a word when stored: a note is one thing, not a paste.
NOTE_CHARS = 600
# Each of the person, place fields is cut to this.
NAME_CHARS = 80
# The most search terms one question turns into.
MAX_TERMS = 12

# Words that carry no meaning for recall: question words, the asking itself, pronouns. Without
# them "what do I know about Raj?" searches for "raj" alone.
_STOP_WORDS = """
    a about above after again all also am an and any anyone anything are as ask asked at be been
    before being but by can could did do does doing done ever for from get girl got guy had has
    have having he her here hers him his how i if in info into is it its just knew know let me
    mention mentioned my myself note noted notes of on one or our recall remember remembered
    said say says she should so some somebody someone something tell than that the their them
    then there these they thing things this those to told up us was we were what whats when
    where which who whom why will with would you your yours
"""
_STOP = frozenset(_STOP_WORDS.split())
_WORD = re.compile(r"\w+", re.UNICODE)


@dataclass(frozen=True)
class Note:
    """One stored note, as read back from the store."""

    id: int
    kind: NoteKind
    text: str
    created_at: datetime
    project_slug: str | None = None
    person: str | None = None
    place: str | None = None
    resurface_on: date | None = None
    source: str = "chat"
    facts: dict[str, Any] = field(default_factory=dict)
    source_message_id: int | None = None


def search_terms(text: str, limit: int | None = MAX_TERMS) -> list[str]:
    """The meaningful words of a question, lowercased, in order, without repeats.

    "What do I know about Raj?" -> ["raj"]; "where was that plot in Bhopal?" -> ["plot",
    "bhopal"]. Single letters and pure stop words are dropped; numbers are kept ("15 lakh").
    At most `limit` terms (None: all of them).
    """
    out: list[str] = []
    for raw in _WORD.findall(text.lower()):
        word = raw.strip("_")
        if not word or word in _STOP or (len(word) < 2 and not word.isdigit()):
            continue
        if word not in out:
            out.append(word)
    return out if limit is None else out[:limit]


def fts_query(terms: list[str]) -> str:
    """An FTS5 MATCH expression: any of the terms, each quoted so no word is read as syntax."""
    return " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)


def clean_text(text: str, limit: int) -> str | None:
    """One line, at most `limit` characters, cut on a word; None when nothing is left."""
    flat = " ".join(text.split())
    if not flat:
        return None
    if len(flat) <= limit:
        return flat
    cut = flat[: limit - 1].rsplit(" ", 1)[0] or flat[: limit - 1]
    return cut + "…"


def note_tags(note: Note) -> str:
    """'fact · forex-brokerage · Raj' : the kind and whatever the note is tied to."""
    parts: list[str] = [note.kind]
    if note.project_slug:
        parts.append(note.project_slug)
    if note.person and note.person.lower() not in note.text.lower():
        parts.append(note.person)
    if note.place and note.place.lower() not in note.text.lower():
        parts.append(note.place)
    return " · ".join(parts)


def note_line(note: Note, today: date, tz: tzinfo) -> str:
    """'3 Dec: the forex licence costs 15 lakh (fact · forex-brokerage)'.

    The date is the local day it was noted, in the captain's zone `tz`.
    """
    day = note.created_at.astimezone(tz).date()
    when = "today" if day == today else f"{day.day} {day:%b}"
    if day.year != today.year:
        when += f" {day.year}"
    again = f", see again {long_day(note.resurface_on)}" if note.resurface_on else ""
    return f"{when}: {note.text} ({note_tags(note)}{again})"
