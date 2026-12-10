"""The memory notes store: write a note, recall notes. The API the intake and profile ships use.

    notes = store.notes                     # or Notes(conn, tz) on a bare connection
    note = notes.add_note("fact", "the forex licence costs 15 lakh", now=now,
                          project_slug="forex-brokerage")
    found = notes.recall("what was the forex licence cost?")   # -> [note], best match first

Recall is code only (SQLite FTS5, no model call): the meaningful words of the question, any
of them, ranked by BM25 with a match on the person, place or project weighing more than one
in the text. Forgotten notes are out of the index, so they are never recalled.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping
from datetime import date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from second_brain.core.model import UNDO_WINDOW_MINUTES
from second_brain.core.notes import (
    NAME_CHARS,
    NOTE_CHARS,
    NOTE_KINDS,
    Note,
    NoteKind,
    NoteSource,
    clean_text,
    fts_query,
    search_terms,
)
from second_brain.core.timeutil import from_db, to_db

# How many notes recall gives back unless asked for another number.
RECALL_LIMIT = 8
# BM25 weights per FTS column (text, person, place, project, kind): naming who or where a note
# is about, or its project, is a stronger match than a word somewhere in the text; its kind
# ("ideas", "decisions") is the weakest.
_WEIGHTS = "1.0, 4.0, 3.0, 2.0, 0.5"

_SELECT = """
SELECT n.*, p.slug AS project_slug FROM memory_notes n
LEFT JOIN projects p ON p.id = n.project_id
"""


def _row_to_note(row: sqlite3.Row) -> Note:
    return Note(
        id=int(row["id"]),
        kind=cast(NoteKind, row["kind"]),
        text=row["text"],
        created_at=from_db(row["created_at"]),
        project_slug=row["project_slug"],
        person=row["person"],
        place=row["place"],
        resurface_on=date.fromisoformat(row["resurface_on"]) if row["resurface_on"] else None,
        source=row["source"],
        facts=json.loads(row["facts"]) if row["facts"] else {},
        source_message_id=row["source_message_id"],
    )


class Notes:
    """Memory notes over one SQLite connection. Every method is a single statement or one
    transaction, so it is safe to call from inside or outside `Store.tx()`."""

    def __init__(self, conn: sqlite3.Connection, tz: ZoneInfo) -> None:
        self.conn = conn
        self.tz = tz

    # -- writing ------------------------------------------------------------------------

    def add_note(
        self,
        kind: NoteKind,
        text: str,
        *,
        now: datetime,
        project_slug: str | None = None,
        person: str | None = None,
        place: str | None = None,
        resurface_on: date | None = None,
        source: NoteSource = "chat",
        facts: Mapping[str, Any] | None = None,
        source_message_id: int | None = None,
    ) -> Note:
        """Store one note and index it for recall. Returns it as stored.

        `kind` must be one of NOTE_KINDS and `text` must have words in it (ValueError
        otherwise). Text is flattened to one line and cut at NOTE_CHARS; person and place at
        NAME_CHARS. A `project_slug` that names no project is dropped (the note is kept,
        unfiled) rather than failing: it usually comes from the model's reading. `facts` is
        any JSON-serialisable structure code extracted (coordinates, a phone number).
        `source_message_id` is the message (or tap) that wrote it: Undo for that message
        forgets the note.
        """
        if kind not in NOTE_KINDS:
            raise ValueError(f"unknown note kind {kind!r}; one of {', '.join(NOTE_KINDS)}")
        body = clean_text(text, NOTE_CHARS)
        if body is None:
            raise ValueError("a note needs some text")
        project_id = None
        if project_slug:
            row = self.conn.execute(
                "SELECT id FROM projects WHERE slug = ?", (project_slug.strip().lower(),)
            ).fetchone()
            project_id = int(row[0]) if row else None
        stamp = to_db(now)
        cur = self.conn.execute(
            "INSERT INTO memory_notes (kind, text, project_id, person, place, resurface_on,"
            " source, facts, source_message_id, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                body,
                project_id,
                clean_text(person or "", NAME_CHARS),
                clean_text(place or "", NAME_CHARS),
                resurface_on.isoformat() if resurface_on else None,
                source,
                json.dumps(dict(facts), ensure_ascii=False, default=str) if facts else None,
                source_message_id,
                stamp,
                stamp,
            ),
        )
        note = self.get(int(cur.lastrowid or 0))
        assert note is not None
        return note

    def forget(self, note_id: int, now: datetime) -> bool:
        """Take a note out of recall for good (it stays in the table). False if already gone."""
        cur = self.conn.execute(
            "UPDATE memory_notes SET status = 'forgotten', forgotten_at = ?, updated_at = ?"
            " WHERE id = ? AND status = 'active'",
            (to_db(now), to_db(now), note_id),
        )
        return cur.rowcount > 0

    # -- reading ------------------------------------------------------------------------

    def get(self, note_id: int) -> Note | None:
        """A note by id, forgotten or not."""
        row = self.conn.execute(_SELECT + " WHERE n.id = ?", (note_id,)).fetchone()
        return _row_to_note(row) if row else None

    def is_active(self, note_id: int) -> bool:
        """The note exists and is not forgotten."""
        row = self.conn.execute(
            "SELECT 1 FROM memory_notes WHERE id = ? AND status = 'active'", (note_id,)
        ).fetchone()
        return row is not None

    def recall(
        self,
        query: str,
        *,
        limit: int = RECALL_LIMIT,
        kinds: Collection[NoteKind] = (),
        project_slug: str | None = None,
    ) -> list[Note]:
        """The active notes that best match `query`, best first, at most `limit`.

        `query` is free text (his question, or a few search words): its meaningful words are
        searched, any of them, in the note's text, person, place, project and kind. `kinds` and
        `project_slug` narrow the result. With no meaningful words, a `project_slug` or
        `kinds` filter gives the newest notes that match it, and no filter gives nothing.
        """
        terms = search_terms(query)
        where: list[str] = ["n.status = 'active'"]
        args: list[Any] = []
        if kinds:
            where.append(f"n.kind IN ({', '.join('?' for _ in kinds)})")
            args.extend(kinds)
        if project_slug:
            where.append("p.slug = ?")
            args.append(project_slug.strip().lower())
        if terms:
            sql = (
                "SELECT n.*, p.slug AS project_slug FROM memory_notes_fts f"
                " JOIN memory_notes n ON n.id = f.rowid"
                " LEFT JOIN projects p ON p.id = n.project_id"
                f" WHERE memory_notes_fts MATCH ? AND {' AND '.join(where)}"
                f" ORDER BY bm25(memory_notes_fts, {_WEIGHTS}), n.id DESC LIMIT ?"
            )
            rows = self.conn.execute(sql, [fts_query(terms), *args, limit]).fetchall()
        elif len(where) > 1:
            sql = _SELECT + f" WHERE {' AND '.join(where)} ORDER BY n.id DESC LIMIT ?"
            rows = self.conn.execute(sql, [*args, limit]).fetchall()
        else:
            rows = []
        return [_row_to_note(r) for r in rows]

    def recent(self, limit: int = RECALL_LIMIT) -> list[Note]:
        """The newest active notes, newest first."""
        rows = self.conn.execute(
            _SELECT + " WHERE n.status = 'active' ORDER BY n.id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [_row_to_note(r) for r in rows]

    def active(self, limit: int = 2000) -> list[Note]:
        """His active notes, newest first, at most `limit` (the profile reads these)."""
        rows = self.conn.execute(
            _SELECT + " WHERE n.status = 'active' ORDER BY n.id DESC LIMIT ?", (limit,)
        ).fetchall()
        return [_row_to_note(r) for r in rows]

    def created_between(self, start: datetime, end: datetime) -> list[Note]:
        """Active notes written in [start, end), oldest first."""
        rows = self.conn.execute(
            _SELECT + " WHERE n.status = 'active' AND n.created_at >= ? AND n.created_at < ?"
            " ORDER BY n.created_at, n.id",
            (to_db(start), to_db(end)),
        ).fetchall()
        return [_row_to_note(r) for r in rows]

    def resurfacing(self, first: date, last: date) -> list[Note]:
        """Active notes he asked to see again on a local day in [first, last], soonest first."""
        rows = self.conn.execute(
            _SELECT + " WHERE n.status = 'active' AND n.resurface_on BETWEEN ? AND ?"
            " ORDER BY n.resurface_on, n.id",
            (first.isoformat(), last.isoformat()),
        ).fetchall()
        return [_row_to_note(r) for r in rows]

    def count(self) -> int:
        return int(
            self.conn.execute(
                "SELECT count(*) FROM memory_notes WHERE status = 'active'"
            ).fetchone()[0]
        )

    # -- undo ---------------------------------------------------------------------------

    def undoable_ops(self, now: datetime) -> list[int]:
        """Messages or taps from the undo window that wrote notes still active, newest first."""
        since = to_db(now - timedelta(minutes=UNDO_WINDOW_MINUTES))
        rows = self.conn.execute(
            "SELECT DISTINCT source_message_id FROM memory_notes WHERE status = 'active'"
            " AND source_message_id IS NOT NULL AND created_at >= ?"
            " ORDER BY source_message_id DESC",
            (since,),
        ).fetchall()
        return [int(r[0]) for r in rows]

    def undo(self, op: int, now: datetime) -> list[Note]:
        """Forget the notes message or tap `op` wrote, if that was within the undo window."""
        if op not in self.undoable_ops(now):
            return []
        rows = self.conn.execute(
            _SELECT + " WHERE n.source_message_id = ? AND n.status = 'active' ORDER BY n.id",
            (op,),
        ).fetchall()
        self.conn.execute(
            "UPDATE memory_notes SET status = 'forgotten', forgotten_at = ?, updated_at = ?"
            " WHERE source_message_id = ? AND status = 'active'",
            (to_db(now), to_db(now), op),
        )
        return [_row_to_note(r) for r in rows]
