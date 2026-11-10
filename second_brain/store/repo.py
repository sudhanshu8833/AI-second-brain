"""All reads and writes. Every item mutation appends an item_events row; undo replays `before`."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from second_brain.core.model import (
    MOOD_TTL_HOURS,
    UNDO_WINDOW_MINUTES,
    Energy,
    Item,
    Mood,
    Project,
    Status,
)
from second_brain.core.timeutil import from_db, iso_week, local_date, to_db

# Columns a mutation may change; each is snapshotted into the event payload for undo.
_MUTABLE = (
    "title",
    "project_id",
    "priority",
    "estimate_min",
    "energy",
    "status",
    "soft_deadline",
    "last_touched_at",
    "started_at",
    "done_at",
    "surfaced_count",
)

_ITEM_SELECT = """
SELECT i.*, p.slug AS project_slug, p.importance AS project_importance,
       p.status AS project_status
FROM items i JOIN projects p ON p.id = i.project_id
"""


@dataclass(frozen=True)
class UndoneChange:
    item_id: int
    title: str
    kind: str


def _opt_ts(text: str | None) -> datetime | None:
    return from_db(text) if text else None


def _row_to_item(row: sqlite3.Row) -> Item:
    deadline = row["soft_deadline"]
    return Item(
        id=row["id"],
        title=row["title"],
        project_id=row["project_id"],
        project_slug=row["project_slug"],
        project_importance=row["project_importance"],
        priority=row["priority"],
        estimate_min=row["estimate_min"],
        energy=cast(Energy, row["energy"]),
        status=cast(Status, row["status"]),
        soft_deadline=date.fromisoformat(deadline) if deadline else None,
        created_at=from_db(row["created_at"]),
        last_touched_at=from_db(row["last_touched_at"]),
        started_at=_opt_ts(row["started_at"]),
        done_at=_opt_ts(row["done_at"]),
        surfaced_count=row["surfaced_count"],
        project_active=row["project_status"] == "active",
    )


def _row_to_project(row: sqlite3.Row) -> Project:
    keywords = json.loads(row["keywords"]) if row["keywords"] else []
    return Project(
        id=row["id"],
        slug=row["slug"],
        title=row["title"],
        importance=row["importance"],
        status=row["status"],
        keywords=tuple(str(k) for k in keywords),
        is_system=bool(row["is_system"]),
    )


class Store:
    def __init__(self, conn: sqlite3.Connection, tz: ZoneInfo) -> None:
        self.conn = conn
        self.tz = tz

    @contextmanager
    def tx(self) -> Iterator[None]:
        """One write transaction; nested calls join the outer one."""
        if self.conn.in_transaction:
            yield
            return
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            self.conn.execute("ROLLBACK")
            raise
        self.conn.execute("COMMIT")

    def week_of(self, ts: datetime) -> str:
        return iso_week(local_date(ts, self.tz))

    # -- messages -----------------------------------------------------------------------

    def record_message(
        self,
        direction: str,
        text: str,
        at: datetime,
        telegram_message_id: int | None = None,
        parsed_intent: Mapping[str, Any] | None = None,
        model_usage: Mapping[str, Any] | None = None,
    ) -> int:
        cur = self.conn.execute(
            "INSERT INTO messages (telegram_message_id, direction, at, text, parsed_intent,"
            " model_usage) VALUES (?, ?, ?, ?, ?, ?)",
            (
                telegram_message_id,
                direction,
                to_db(at),
                text,
                json.dumps(parsed_intent, default=str) if parsed_intent is not None else None,
                json.dumps(model_usage, default=str) if model_usage is not None else None,
            ),
        )
        return int(cur.lastrowid or 0)

    # -- projects and buckets -----------------------------------------------------------

    def projects(self, active_only: bool = False) -> list[Project]:
        sql = "SELECT * FROM projects"
        if active_only:
            sql += " WHERE status = 'active'"
        return [_row_to_project(r) for r in self.conn.execute(sql + " ORDER BY slug")]

    def project_by_slug(self, slug: str) -> Project | None:
        row = self.conn.execute("SELECT * FROM projects WHERE slug = ?", (slug,)).fetchone()
        return _row_to_project(row) if row else None

    def project_by_id(self, project_id: int) -> Project | None:
        row = self.conn.execute("SELECT * FROM projects WHERE id = ?", (project_id,)).fetchone()
        return _row_to_project(row) if row else None

    def upsert_project(
        self, slug: str, title: str, importance: int, keywords: list[str], now: datetime
    ) -> bool:
        """Create or update a project; returns True when it was created."""
        ts = to_db(now)
        existing = self.project_by_slug(slug)
        if existing is None:
            self.conn.execute(
                "INSERT INTO projects (slug, title, importance, keywords, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (slug, title, importance, json.dumps(keywords), ts, ts),
            )
            return True
        self.conn.execute(
            "UPDATE projects SET title = ?, importance = ?, keywords = ?, updated_at = ?"
            " WHERE id = ?",
            (title, importance, json.dumps(keywords), ts, existing.id),
        )
        return False

    def buckets(self) -> list[tuple[str, str]]:
        rows = self.conn.execute(
            "SELECT slug, title FROM buckets WHERE status = 'active' ORDER BY slug"
        )
        return [(r["slug"], r["title"]) for r in rows]

    def bucket_exists(self, slug: str) -> bool:
        row = self.conn.execute("SELECT 1 FROM buckets WHERE slug = ?", (slug,)).fetchone()
        return row is not None

    def create_bucket(self, slug: str, title: str, kind: str, now: datetime) -> None:
        ts = to_db(now)
        self.conn.execute(
            "INSERT INTO buckets (slug, title, kind, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (slug, title, kind, ts, ts),
        )

    # -- items --------------------------------------------------------------------------

    def get_item(self, item_id: int) -> Item | None:
        row = self.conn.execute(_ITEM_SELECT + " WHERE i.id = ?", (item_id,)).fetchone()
        return _row_to_item(row) if row else None

    def open_items(self) -> list[Item]:
        rows = self.conn.execute(
            _ITEM_SELECT + " WHERE i.status IN ('table', 'doing') ORDER BY i.id"
        )
        return [_row_to_item(r) for r in rows]

    def _event(
        self, item_id: int, kind: str, now: datetime, payload: Mapping[str, Any] | None
    ) -> None:
        self.conn.execute(
            "INSERT INTO item_events (item_id, kind, at, iso_week, payload) VALUES (?, ?, ?, ?, ?)",
            (
                item_id,
                kind,
                to_db(now),
                self.week_of(now),
                json.dumps(payload, default=str) if payload is not None else None,
            ),
        )

    def create_item(
        self,
        *,
        title: str,
        project_id: int,
        priority: int,
        estimate_min: int,
        energy: Energy,
        soft_deadline: date | None,
        tag_confidence: float | None,
        source_message_id: int | None,
        now: datetime,
        op: int,
    ) -> int:
        ts = to_db(now)
        with self.tx():
            cur = self.conn.execute(
                "INSERT INTO items (title, project_id, priority, estimate_min, energy,"
                " soft_deadline, created_at, last_touched_at, source_message_id, tag_confidence,"
                " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    title,
                    project_id,
                    priority,
                    estimate_min,
                    energy,
                    soft_deadline.isoformat() if soft_deadline else None,
                    ts,
                    ts,
                    source_message_id,
                    tag_confidence,
                    ts,
                ),
            )
            item_id = int(cur.lastrowid or 0)
            self._event(item_id, "created", now, {"op": op, "undoable": True})
        return item_id

    def mutate_item(
        self,
        item_id: int,
        changes: Mapping[str, Any],
        kind: str,
        now: datetime,
        op: int,
        *,
        touch: bool = True,
        assign_week: str | None = None,
        undoable: bool = True,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        """Apply `changes`, snapshot what they replace, and append one event of `kind`."""
        values = dict(changes)
        if touch:
            values["last_touched_at"] = to_db(now)
        unknown = set(values) - set(_MUTABLE)
        if unknown:
            raise ValueError(f"not mutable: {sorted(unknown)}")
        with self.tx():
            row = self.conn.execute(
                f"SELECT {', '.join(values)} FROM items WHERE id = ?", (item_id,)
            ).fetchone()
            if row is None:
                raise KeyError(item_id)
            before = {k: row[k] for k in values}
            payload: dict[str, Any] = {
                "op": op,
                "undoable": undoable,
                "before": before,
                "after": values,
            }
            if extra:
                payload.update(extra)
            assignments = ", ".join(f"{k} = ?" for k in values)
            self.conn.execute(
                f"UPDATE items SET {assignments}, updated_at = ? WHERE id = ?",
                (*values.values(), to_db(now), item_id),
            )
            if assign_week is not None:
                cur = self.conn.execute(
                    "INSERT OR IGNORE INTO item_weeks (item_id, iso_week, assigned_at, assigned_by)"
                    " VALUES (?, ?, ?, 'captain')",
                    (item_id, assign_week, to_db(now)),
                )
                if cur.rowcount:
                    payload["assigned_week"] = assign_week
            self._event(item_id, kind, now, payload)

    def record_surfaced(self, item_ids: list[int], now: datetime, op: int) -> None:
        """Shown in an Ask slice. Not a touch: it only counts, so skipping can be noticed."""
        if not item_ids:
            return
        with self.tx():
            for item_id in item_ids:
                self.conn.execute(
                    "UPDATE items SET surfaced_count = surfaced_count + 1 WHERE id = ?", (item_id,)
                )
                self._event(item_id, "surfaced", now, {"op": op})

    def assigned_ids(self, week: str) -> set[int]:
        rows = self.conn.execute("SELECT item_id FROM item_weeks WHERE iso_week = ?", (week,))
        return {int(r[0]) for r in rows}

    def undo(self, now: datetime, op: int, target: int | None = None) -> list[UndoneChange]:
        """Revert one captain change from the last 10 minutes that is not already undone.

        With no `target`, the newest one; otherwise the change made by message or tap `target`
        (the Undo button under a filing undoes that filing, whatever came after it).
        """
        since = to_db(now - timedelta(minutes=UNDO_WINDOW_MINUTES))
        undone_ops = {
            int(r[0])
            for r in self.conn.execute(
                "SELECT json_extract(payload, '$.undo_of') FROM item_events"
                " WHERE json_extract(payload, '$.undo_of') IS NOT NULL"
            )
        }
        candidates = [
            int(r[0])
            for r in self.conn.execute(
                "SELECT json_extract(payload, '$.op') FROM item_events"
                " WHERE at >= ? AND json_extract(payload, '$.undoable') = 1 ORDER BY id DESC",
                (since,),
            )
            if int(r[0]) not in undone_ops
        ]
        if target is None:
            target = candidates[0] if candidates else None
        elif target not in candidates:
            target = None
        if target is None:
            return []
        with self.tx():
            return self._revert_op(target, now, op)

    def _revert_op(self, target: int, now: datetime, op: int) -> list[UndoneChange]:
        events = self.conn.execute(
            "SELECT * FROM item_events WHERE json_extract(payload, '$.op') = ?"
            " AND json_extract(payload, '$.undoable') = 1 ORDER BY id DESC",
            (target,),
        ).fetchall()
        changed: list[UndoneChange] = []
        for ev in events:
            payload = json.loads(ev["payload"])
            item_id = int(ev["item_id"])
            if ev["kind"] == "created":
                restore: dict[str, Any] = {"status": "dropped"}
                kind = "dropped"
            else:
                restore = dict(payload["before"])
                kind = "edited"
            week = payload.get("assigned_week")
            if week:
                self.conn.execute(
                    "DELETE FROM item_weeks WHERE item_id = ? AND iso_week = ?", (item_id, week)
                )
            self.mutate_item(
                item_id,
                restore,
                kind,
                now,
                op,
                touch=False,
                undoable=False,
                extra={"undo_of": target},
            )
            item = self.get_item(item_id)
            changed.append(UndoneChange(item_id, item.title if item else "", str(ev["kind"])))
        return changed

    # -- mood ---------------------------------------------------------------------------

    def log_mood(
        self, energy: Energy, minutes: int | None, raw_text: str | None, now: datetime
    ) -> None:
        self.conn.execute(
            "INSERT INTO mood_log (at, energy, minutes_available, raw_text) VALUES (?, ?, ?, ?)",
            (to_db(now), energy, minutes, raw_text),
        )

    def current_mood(self, now: datetime) -> Mood | None:
        """The latest mood within 3 hours; after that the captain is back to 'any'."""
        row = self.conn.execute(
            "SELECT * FROM mood_log WHERE at >= ? AND at <= ? ORDER BY at DESC, id DESC LIMIT 1",
            (to_db(now - timedelta(hours=MOOD_TTL_HOURS)), to_db(now)),
        ).fetchone()
        if row is None:
            return None
        return Mood(
            energy=cast(Energy, row["energy"]),
            minutes_available=row["minutes_available"],
            at=from_db(row["at"]),
        )
