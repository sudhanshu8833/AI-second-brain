"""All reads and writes. Every item mutation appends an item_events row; undo replays `before`."""

from __future__ import annotations

import json
import random
import sqlite3
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any, cast
from zoneinfo import ZoneInfo

from second_brain.core.feelings import Feeling, FeelingSource, score_of
from second_brain.core.model import (
    MOOD_TTL_HOURS,
    UNDO_WINDOW_MINUTES,
    Area,
    AreaKind,
    Energy,
    Habit,
    Item,
    Mood,
    Project,
    Status,
)
from second_brain.core.push import NudgeKind, NudgeRecord, NudgeResponse, PushKind
from second_brain.core.remind import Reminder, ReminderStatus
from second_brain.core.restdays import month_key, roll_rest_days
from second_brain.core.timeutil import from_db, iso_week, local_date, to_db
from second_brain.store.notes import Notes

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
       p.status AS project_status, a.slug AS area_slug, a.kind AS area_kind
FROM items i JOIN projects p ON p.id = i.project_id
LEFT JOIN areas a ON a.id = p.area_id
"""

_PROJECT_SELECT = """
SELECT p.*, a.slug AS area_slug FROM projects p LEFT JOIN areas a ON a.id = p.area_id
"""


def idea_marker(note_id: int) -> str:
    """What a task made from an idea note carries in its notes, so the idea files only once."""
    return f"from idea note {note_id}"


@dataclass(frozen=True)
class UndoneChange:
    item_id: int
    title: str
    kind: str


@dataclass(frozen=True)
class StoredMessage:
    id: int
    direction: str
    at: datetime
    text: str


@dataclass(frozen=True)
class StoredBucket:
    slug: str
    title: str
    created_at: datetime


@dataclass(frozen=True)
class SpendLine:
    """One purpose's share of a month's Claude spend."""

    purpose: str
    calls: int
    usd: float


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
        area_slug=row["area_slug"],
        area_kind=cast(AreaKind | None, row["area_kind"]),
        origin=row["origin"],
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
        area_slug=row["area_slug"],
    )


def _row_to_area(row: sqlite3.Row) -> Area:
    return Area(
        id=row["id"],
        slug=row["slug"],
        title=row["title"],
        kind=cast(AreaKind, row["kind"]),
        position=row["position"],
    )


class Store:
    def __init__(self, conn: sqlite3.Connection, tz: ZoneInfo) -> None:
        self.conn = conn
        self.tz = tz
        # Memory notes and their recall: see second_brain.store.notes.
        self.notes = Notes(conn, tz)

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

    def recent_messages(
        self, since: datetime, limit: int, before_id: int | None = None
    ) -> list[StoredMessage]:
        """The last `limit` messages no older than `since` (and before message `before_id`).

        Oldest first, so it reads as a conversation.
        """
        rows = self.conn.execute(
            "SELECT id, direction, at, text FROM messages WHERE at >= ? AND (? IS NULL OR id < ?)"
            " ORDER BY id DESC LIMIT ?",
            (to_db(since), before_id, before_id, limit),
        ).fetchall()
        return [
            StoredMessage(int(r["id"]), r["direction"], from_db(r["at"]), r["text"])
            for r in reversed(rows)
        ]

    # -- projects and buckets -----------------------------------------------------------

    def projects(self, active_only: bool = False) -> list[Project]:
        sql = _PROJECT_SELECT
        if active_only:
            sql += " WHERE p.status = 'active'"
        return [_row_to_project(r) for r in self.conn.execute(sql + " ORDER BY p.slug")]

    def project_by_slug(self, slug: str) -> Project | None:
        row = self.conn.execute(_PROJECT_SELECT + " WHERE p.slug = ?", (slug,)).fetchone()
        return _row_to_project(row) if row else None

    def project_by_id(self, project_id: int) -> Project | None:
        row = self.conn.execute(_PROJECT_SELECT + " WHERE p.id = ?", (project_id,)).fetchone()
        return _row_to_project(row) if row else None

    def upsert_project(
        self,
        slug: str,
        title: str,
        importance: int,
        keywords: list[str],
        now: datetime,
        area_slug: str | None = None,
    ) -> bool:
        """Create or update a project; returns True when it was created.

        `area_slug` sets the project's area; None leaves it as it is.
        """
        ts = to_db(now)
        area = self.area_by_slug(area_slug) if area_slug else None
        if area_slug and area is None:
            raise KeyError(area_slug)
        existing = self.project_by_slug(slug)
        if existing is None:
            self.conn.execute(
                "INSERT INTO projects (slug, title, importance, keywords, area_id, created_at,"
                " updated_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (slug, title, importance, json.dumps(keywords), area.id if area else None, ts, ts),
            )
            return True
        self.conn.execute(
            "UPDATE projects SET title = ?, importance = ?, keywords = ?,"
            " area_id = COALESCE(?, area_id), updated_at = ? WHERE id = ?",
            (title, importance, json.dumps(keywords), area.id if area else None, ts, existing.id),
        )
        return False

    # -- areas --------------------------------------------------------------------------

    def areas(self) -> list[Area]:
        rows = self.conn.execute("SELECT * FROM areas ORDER BY position")
        return [_row_to_area(r) for r in rows]

    def area_by_slug(self, slug: str) -> Area | None:
        row = self.conn.execute("SELECT * FROM areas WHERE slug = ?", (slug,)).fetchone()
        return _row_to_area(row) if row else None

    def buckets(self) -> list[tuple[str, str]]:
        rows = self.conn.execute(
            "SELECT slug, title FROM buckets WHERE status = 'active' ORDER BY slug"
        )
        return [(r["slug"], r["title"]) for r in rows]

    def newest_bucket(self, since: datetime) -> StoredBucket | None:
        """The dream or aspiration saved most recently since `since`, if any."""
        row = self.conn.execute(
            "SELECT slug, title, created_at FROM buckets WHERE created_at >= ?"
            " ORDER BY created_at DESC, id DESC LIMIT 1",
            (to_db(since),),
        ).fetchone()
        if row is None:
            return None
        return StoredBucket(row["slug"], row["title"], from_db(row["created_at"]))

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
        origin: str | None = None,
        external_key: str | None = None,
        notes: str | None = None,
        undoable: bool = True,
    ) -> int:
        ts = to_db(now)
        with self.tx():
            cur = self.conn.execute(
                "INSERT INTO items (title, project_id, priority, estimate_min, energy,"
                " soft_deadline, created_at, last_touched_at, source_message_id, tag_confidence,"
                " updated_at, origin, external_key, notes)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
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
                    origin,
                    external_key,
                    notes,
                ),
            )
            item_id = int(cur.lastrowid or 0)
            payload: dict[str, Any] = {"op": op, "undoable": undoable}
            if origin:
                payload["origin"] = origin
            self._event(item_id, "created", now, payload)
        return item_id

    def done_between(self, start: datetime, end: datetime) -> list[Item]:
        """Items closed in [start, end), in the order they were closed."""
        rows = self.conn.execute(
            _ITEM_SELECT + " WHERE i.status = 'done' AND i.done_at >= ? AND i.done_at < ?"
            " ORDER BY i.done_at, i.id",
            (to_db(start), to_db(end)),
        )
        return [_row_to_item(r) for r in rows]

    def recent_filings(self, since: datetime, limit: int = 5) -> list[tuple[int, list[Item]]]:
        """The captain's latest filings since `since`, newest first: (op, items it created).

        A filing is one captain message or tap that created items; pushes from other projects
        are not undoable and never show up here.
        """
        ops = [
            int(r[0])
            for r in self.conn.execute(
                "SELECT json_extract(payload, '$.op') FROM item_events WHERE kind = 'created'"
                " AND json_extract(payload, '$.undoable') = 1 AND at >= ?"
                " GROUP BY json_extract(payload, '$.op') ORDER BY MAX(id) DESC LIMIT ?",
                (to_db(since), limit),
            )
        ]
        out: list[tuple[int, list[Item]]] = []
        for op in ops:
            ids = [
                int(r[0])
                for r in self.conn.execute(
                    "SELECT item_id FROM item_events WHERE kind = 'created'"
                    " AND json_extract(payload, '$.op') = ? ORDER BY item_id",
                    (op,),
                )
            ]
            items = [i for i in (self.get_item(x) for x in ids) if i is not None]
            out.append((op, items))
        return out

    def find_items(self, terms: Sequence[str], limit: int = 5) -> list[Item]:
        """Items (not dropped) whose title has any of `terms`: open ones first, then newest."""
        if not terms:
            return []
        likes = " OR ".join("lower(i.title) LIKE ? ESCAPE '\\'" for _ in terms)
        args: list[Any] = [
            "%" + t.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            for t in terms
        ]
        rows = self.conn.execute(
            _ITEM_SELECT + f" WHERE ({likes}) AND i.status != 'dropped'"
            " ORDER BY i.status IN ('table', 'doing') DESC, i.id DESC LIMIT ?",
            [*args, limit],
        ).fetchall()
        return [_row_to_item(r) for r in rows]

    def item_by_external_key(self, origin: str, external_key: str) -> Item | None:
        row = self.conn.execute(
            _ITEM_SELECT + " WHERE i.origin = ? AND i.external_key = ?", (origin, external_key)
        ).fetchone()
        return _row_to_item(row) if row else None

    def item_from_idea(self, note_id: int) -> Item | None:
        """The open task an idea note was made into with its "Make it a task" button, if any."""
        row = self.conn.execute(
            _ITEM_SELECT + " WHERE i.notes = ? AND i.status NOT IN ('dropped', 'done')"
            " ORDER BY i.id DESC",
            (idea_marker(note_id),),
        ).fetchone()
        return _row_to_item(row) if row else None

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

    def undoable_ops(self, now: datetime) -> list[int]:
        """Messages or taps from the last 10 minutes whose item changes are not undone yet,
        newest first."""
        since = to_db(now - timedelta(minutes=UNDO_WINDOW_MINUTES))
        undone_ops = {
            int(r[0])
            for r in self.conn.execute(
                "SELECT json_extract(payload, '$.undo_of') FROM item_events"
                " WHERE json_extract(payload, '$.undo_of') IS NOT NULL"
            )
        }
        ops: list[int] = []
        for r in self.conn.execute(
            "SELECT json_extract(payload, '$.op') FROM item_events"
            " WHERE at >= ? AND json_extract(payload, '$.undoable') = 1 ORDER BY id DESC",
            (since,),
        ):
            if int(r[0]) not in undone_ops and int(r[0]) not in ops:
                ops.append(int(r[0]))
        return ops

    def undo(self, now: datetime, op: int, target: int | None = None) -> list[UndoneChange]:
        """Revert one captain change from the last 10 minutes that is not already undone.

        With no `target`, the newest one; otherwise the change made by message or tap `target`
        (the Undo button under a filing undoes that filing, whatever came after it).
        """
        candidates = self.undoable_ops(now)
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
        raw = row["raw_text"]
        return Mood(
            energy=cast(Energy, row["energy"]),
            minutes_available=row["minutes_available"],
            at=from_db(row["at"]),
            said=raw if raw and not raw.startswith("tap:") else None,
        )

    # -- habits -------------------------------------------------------------------------

    def habits(self) -> list[Habit]:
        rows = self.conn.execute(
            "SELECT h.*, p.slug AS project_slug FROM habits h JOIN projects p"
            " ON p.id = h.project_id WHERE h.active = 1 ORDER BY h.position, h.id"
        )
        return [Habit(r["id"], r["slug"], r["title"], r["project_slug"]) for r in rows]

    def habit_by_id(self, habit_id: int) -> Habit | None:
        return next((h for h in self.habits() if h.id == habit_id), None)

    def habits_done(self, day: date) -> set[int]:
        rows = self.conn.execute("SELECT habit_id FROM habit_log WHERE day = ?", (day.isoformat(),))
        return {int(r[0]) for r in rows}

    def log_habit(self, habit_id: int, day: date, now: datetime) -> bool:
        """Mark a habit done for `day`; False when it already was."""
        cur = self.conn.execute(
            "INSERT OR IGNORE INTO habit_log (habit_id, day, at) VALUES (?, ?, ?)",
            (habit_id, day.isoformat(), to_db(now)),
        )
        return cur.rowcount == 1

    def habit_days(self, since: date) -> dict[int, set[date]]:
        """The local days each habit was done on, from `since` on."""
        out: dict[int, set[date]] = {}
        for r in self.conn.execute(
            "SELECT habit_id, day FROM habit_log WHERE day >= ?", (since.isoformat(),)
        ):
            out.setdefault(int(r[0]), set()).add(date.fromisoformat(r[1]))
        return out

    # -- rest days ----------------------------------------------------------------------

    def rest_days(self, month: str) -> list[date]:
        rows = self.conn.execute("SELECT day FROM rest_days WHERE month = ? ORDER BY day", (month,))
        return [date.fromisoformat(r[0]) for r in rows]

    def save_rest_days(self, month: str, days: list[date], now: datetime) -> None:
        with self.tx():
            for day in days:
                self.conn.execute(
                    "INSERT INTO rest_days (day, month, rolled_at) VALUES (?, ?, ?)",
                    (day.isoformat(), month, to_db(now)),
                )

    def ensure_rest_days(self, today: date, rng: random.Random, now: datetime) -> list[date]:
        """The rest days of `today`'s month, rolling them first if the month has none yet."""
        month = month_key(today)
        days = self.rest_days(month)
        if days:
            return days
        days = roll_rest_days(today, rng)
        self.save_rest_days(month, days, now)
        return days

    def is_rest_day(self, day: date) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM rest_days WHERE day = ?", (day.isoformat(),)
        ).fetchone()
        return row is not None

    # -- the day's plan -----------------------------------------------------------------

    def save_plan(self, day: date, mode: str, payload: Mapping[str, Any], now: datetime) -> None:
        ts = to_db(now)
        self.conn.execute(
            "INSERT INTO daily_plans (day, mode, payload, created_at, updated_at)"
            " VALUES (?, ?, ?, ?, ?) ON CONFLICT(day) DO UPDATE SET mode = excluded.mode,"
            " payload = excluded.payload, updated_at = excluded.updated_at",
            (day.isoformat(), mode, json.dumps(payload, default=str), ts, ts),
        )

    def plan_for(self, day: date) -> dict[str, Any] | None:
        """The day's plan as last shown: its mode, the stored payload, and when it was shown."""
        row = self.conn.execute(
            "SELECT mode, payload, updated_at FROM daily_plans WHERE day = ?", (day.isoformat(),)
        ).fetchone()
        if row is None:
            return None
        payload = json.loads(row["payload"])
        return {"mode": row["mode"], **payload, "shown_at": row["updated_at"]}

    # -- intake log ---------------------------------------------------------------------

    def log_intake(
        self,
        kind: str,
        message_id: int,
        payload: Mapping[str, Any],
        now: datetime,
        *,
        status: str,
        file_path: str | None = None,
        file_unique_id: str | None = None,
        detail: str | None = None,
    ) -> int:
        """Record one contact, pin, photo or forward as it arrived (migration 005)."""
        cur = self.conn.execute(
            "INSERT INTO intake_log (kind, message_id, payload, file_path, file_unique_id,"
            " status, detail, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                kind,
                message_id,
                json.dumps(dict(payload), ensure_ascii=False, default=str),
                file_path,
                file_unique_id,
                status,
                detail,
                to_db(now),
            ),
        )
        return int(cur.lastrowid or 0)

    # -- spend ledger -------------------------------------------------------------------

    def record_spend(
        self,
        *,
        model: str,
        purpose: str,
        month: str,
        cost_usd: float,
        now: datetime,
        input_tokens: int = 0,
        output_tokens: int = 0,
        cache_write_tokens: int = 0,
        cache_read_tokens: int = 0,
        estimated: bool = False,
    ) -> None:
        self.conn.execute(
            "INSERT INTO spend_ledger (at, month, model, purpose, input_tokens, output_tokens,"
            " cache_write_tokens, cache_read_tokens, cost_usd, estimated)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                to_db(now),
                month,
                model,
                purpose,
                input_tokens,
                output_tokens,
                cache_write_tokens,
                cache_read_tokens,
                cost_usd,
                int(estimated),
            ),
        )

    def month_spend(self, month: str) -> float:
        row = self.conn.execute(
            "SELECT COALESCE(SUM(cost_usd), 0) FROM spend_ledger WHERE month = ?", (month,)
        ).fetchone()
        return float(row[0])

    def month_spend_by_purpose(self, month: str) -> list[SpendLine]:
        """The month's spend per purpose (parse, talk, morning, coach), largest first."""
        rows = self.conn.execute(
            "SELECT purpose, COUNT(*) AS calls, SUM(cost_usd) AS usd FROM spend_ledger"
            " WHERE month = ? GROUP BY purpose ORDER BY usd DESC, purpose",
            (month,),
        )
        return [SpendLine(r["purpose"], int(r["calls"]), float(r["usd"])) for r in rows]

    # -- the push engine ----------------------------------------------------------------

    def pushes_sent(self, day: date) -> set[PushKind]:
        """The kinds of unasked message already sent on local `day`."""
        rows = self.conn.execute("SELECT kind FROM push_log WHERE day = ?", (day.isoformat(),))
        return {cast(PushKind, r[0]) for r in rows}

    def record_push(self, day: date, kind: PushKind, now: datetime) -> None:
        self.conn.execute(
            "INSERT INTO push_log (day, kind, at) VALUES (?, ?, ?)",
            (day.isoformat(), kind, to_db(now)),
        )

    def last_inbound_at(self) -> datetime | None:
        """When he last wrote or tapped anything."""
        row = self.conn.execute("SELECT MAX(at) FROM messages WHERE direction = 'in'").fetchone()
        return from_db(row[0]) if row and row[0] else None

    def record_nudge(self, item_id: int, kind: NudgeKind, day: date, now: datetime) -> int:
        cur = self.conn.execute(
            "INSERT INTO nudge_log (day, at, kind, item_id) VALUES (?, ?, ?, ?)",
            (day.isoformat(), to_db(now), kind, item_id),
        )
        return int(cur.lastrowid or 0)

    def forget_nudge(self, nudge_id: int) -> None:
        """A nudge that never reached him (the send failed) is not part of the log."""
        self.conn.execute("DELETE FROM nudge_log WHERE id = ?", (nudge_id,))

    def nudge(self, nudge_id: int) -> tuple[int, NudgeRecord] | None:
        """(item_id, record) of one nudge."""
        row = self.conn.execute("SELECT * FROM nudge_log WHERE id = ?", (nudge_id,)).fetchone()
        return (int(row["item_id"]), _row_to_nudge(row)) if row else None

    def nudge_history(self, since: date) -> list[NudgeRecord]:
        rows = self.conn.execute(
            "SELECT * FROM nudge_log WHERE day >= ? ORDER BY day, id", (since.isoformat(),)
        )
        return [_row_to_nudge(r) for r in rows]

    def respond_to_nudge(
        self,
        nudge_id: int,
        response: NudgeResponse,
        now: datetime,
        snooze_until: date | None = None,
    ) -> None:
        """His answer to a nudge. A tap always wins, even over 'ignored' set the day after."""
        self.conn.execute(
            "UPDATE nudge_log SET response = ?, responded_at = ?, snooze_until = ? WHERE id = ?",
            (
                response,
                to_db(now),
                snooze_until.isoformat() if snooze_until else None,
                nudge_id,
            ),
        )

    def resolve_nudges(self, today: date, now: datetime) -> int:
        """Close the nudges of past days he never tapped: 'acted' if he touched the item some
        other way after the nudge (started, closed or edited it by text), else 'ignored'."""
        cur = self.conn.execute(
            "UPDATE nudge_log SET responded_at = ?, response = CASE WHEN"
            " (SELECT last_touched_at FROM items WHERE items.id = nudge_log.item_id) > nudge_log.at"
            " THEN 'acted' ELSE 'ignored' END"
            " WHERE response IS NULL AND day < ?",
            (to_db(now), today.isoformat()),
        )
        return cur.rowcount

    def log_evening_word(self, day: date, word: str, now: datetime) -> None:
        self.conn.execute(
            "INSERT INTO evening_words (day, word, at) VALUES (?, ?, ?)"
            " ON CONFLICT(day) DO UPDATE SET word = excluded.word, at = excluded.at",
            (day.isoformat(), word, to_db(now)),
        )

    def evening_word(self, day: date) -> str | None:
        row = self.conn.execute(
            "SELECT word FROM evening_words WHERE day = ?", (day.isoformat(),)
        ).fetchone()
        return str(row[0]) if row else None

    # -- settings: the dials he turns from the chat --------------------------------------

    def settings(self, prefix: str = "") -> dict[str, str]:
        """Stored settings whose key starts with `prefix`."""
        rows = self.conn.execute(
            "SELECT key, value FROM settings WHERE substr(key, 1, ?) = ?", (len(prefix), prefix)
        )
        return {str(r[0]): str(r[1]) for r in rows}

    def set_setting(self, key: str, value: str | None, now: datetime) -> None:
        """Store one setting; None removes it (the default applies again)."""
        if value is None:
            self.conn.execute("DELETE FROM settings WHERE key = ?", (key,))
            return
        self.conn.execute(
            "INSERT INTO settings (key, value, updated_at) VALUES (?, ?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value,"
            " updated_at = excluded.updated_at",
            (key, value, to_db(now)),
        )

    # -- feelings over time -------------------------------------------------------------

    def log_struggle(self, label: str, said: str | None, now: datetime, op: int | None) -> None:
        """He said he was low, stuck or overwhelmed: one point of his feelings series."""
        self.conn.execute(
            "INSERT INTO feelings (day, at, source, label, score, said, source_message_id)"
            " VALUES (?, ?, 'struggle', ?, ?, ?, ?)",
            (
                local_date(now, self.tz).isoformat(),
                to_db(now),
                label,
                score_of("struggle", label),
                said,
                op or None,
            ),
        )

    def feelings_since(self, since: date) -> list[Feeling]:
        """His feelings series from local day `since` on, oldest first: the evening words, the
        struggles and his active feeling notes."""
        out: list[Feeling] = []
        for r in self.conn.execute(
            "SELECT day, at, word FROM evening_words WHERE day >= ?", (since.isoformat(),)
        ):
            out.append(
                Feeling(
                    day=date.fromisoformat(r["day"]),
                    at=from_db(r["at"]),
                    source="evening",
                    label=r["word"],
                    score=score_of("evening", r["word"]),
                )
            )
        for r in self.conn.execute(
            "SELECT day, at, source, label, score, said FROM feelings WHERE day >= ?",
            (since.isoformat(),),
        ):
            out.append(
                Feeling(
                    day=date.fromisoformat(r["day"]),
                    at=from_db(r["at"]),
                    source=cast(FeelingSource, r["source"]),
                    label=r["label"],
                    score=r["score"],
                    said=r["said"],
                )
            )
        start = datetime(since.year, since.month, since.day, tzinfo=self.tz)
        for r in self.conn.execute(
            "SELECT created_at, text FROM memory_notes WHERE kind = 'feeling'"
            " AND status = 'active' AND created_at >= ?",
            (to_db(start),),
        ):
            at = from_db(r["created_at"])
            out.append(
                Feeling(
                    day=local_date(at, self.tz),
                    at=at,
                    source="note",
                    label="note",
                    score=None,
                    said=r["text"],
                )
            )
        out.sort(key=lambda f: f.at)
        return out

    # -- the profile --------------------------------------------------------------------

    def project_activity(self, since: datetime) -> dict[str, int]:
        """Project slug -> item events plus notes on it since `since` (surfacing excluded:
        being shown a thing is not doing it)."""
        out: dict[str, int] = {}
        for r in self.conn.execute(
            "SELECT p.slug, COUNT(*) FROM item_events e JOIN items i ON i.id = e.item_id"
            " JOIN projects p ON p.id = i.project_id"
            " WHERE e.at >= ? AND e.kind NOT IN ('surfaced', 'assigned') GROUP BY p.slug",
            (to_db(since),),
        ):
            out[str(r[0])] = int(r[1])
        for r in self.conn.execute(
            "SELECT p.slug, COUNT(*) FROM memory_notes n JOIN projects p ON p.id = n.project_id"
            " WHERE n.status = 'active' AND n.created_at >= ? GROUP BY p.slug",
            (to_db(since),),
        ):
            out[str(r[0])] = out.get(str(r[0]), 0) + int(r[1])
        return out

    def save_profile(self, week: str, body: str, text: str, now: datetime) -> None:
        self.conn.execute(
            "INSERT INTO profiles (week, built_at, body, text) VALUES (?, ?, ?, ?)"
            " ON CONFLICT(week) DO UPDATE SET built_at = excluded.built_at,"
            " body = excluded.body, text = excluded.text",
            (week, to_db(now), body, text),
        )

    def latest_profile(self) -> tuple[str, str, str] | None:
        """(ISO week, text, JSON body) of the newest profile."""
        row = self.conn.execute(
            "SELECT week, text, body FROM profiles ORDER BY week DESC LIMIT 1"
        ).fetchone()
        return (str(row[0]), str(row[1]), str(row[2])) if row else None

    def profile_pins(self) -> list[tuple[int, str]]:
        """His own profile lines, oldest first: (id, text)."""
        rows = self.conn.execute(
            "SELECT id, text FROM profile_pins WHERE status = 'active' ORDER BY id"
        )
        return [(int(r[0]), str(r[1])) for r in rows]

    def add_profile_pin(self, text: str, now: datetime) -> None:
        self.conn.execute(
            "INSERT INTO profile_pins (text, created_at) VALUES (?, ?)", (text, to_db(now))
        )

    def drop_profile_pin(self, pin_id: int, now: datetime) -> bool:
        cur = self.conn.execute(
            "UPDATE profile_pins SET status = 'dropped', dropped_at = ?"
            " WHERE id = ? AND status = 'active'",
            (to_db(now), pin_id),
        )
        return cur.rowcount > 0

    # -- the Sunday review --------------------------------------------------------------

    def review_for(self, week: date) -> str | None:
        """The text of the review sent for the week starting on Monday `week`, if any."""
        row = self.conn.execute(
            "SELECT text FROM weekly_reviews WHERE week = ?", (week.isoformat(),)
        ).fetchone()
        return str(row[0]) if row else None

    def save_review(
        self, week: date, facts: str, text: str, model: str | None, now: datetime
    ) -> None:
        self.conn.execute(
            "INSERT INTO weekly_reviews (week, sent_at, facts, text, model) VALUES (?, ?, ?, ?, ?)",
            (week.isoformat(), to_db(now), facts, text, model),
        )

    def items_due_between(self, first: date, last: date) -> list[Item]:
        """Open items whose soft deadline falls on a day in [first, last], soonest first."""
        rows = self.conn.execute(
            _ITEM_SELECT + " WHERE i.status IN ('table', 'doing') AND p.status = 'active'"
            " AND i.soft_deadline BETWEEN ? AND ? ORDER BY i.soft_deadline, i.id",
            (first.isoformat(), last.isoformat()),
        )
        return [_row_to_item(r) for r in rows]

    # -- reminders he asked for ---------------------------------------------------------

    def add_reminder(
        self,
        subject: str,
        due_at: datetime,
        now: datetime,
        *,
        said: str | None = None,
        source_message_id: int | None = None,
        parent_id: int | None = None,
    ) -> Reminder:
        """Keep one reminder. A `parent_id` (the reminder it snoozes) ends that one as snoozed."""
        with self.tx():
            if parent_id is not None:
                self.close_reminder(parent_id, "snoozed", now)
            cur = self.conn.execute(
                "INSERT INTO reminders (subject, due_at, created_at, said, source_message_id,"
                " parent_id) VALUES (?, ?, ?, ?, ?, ?)",
                (subject, to_db(due_at), to_db(now), said, source_message_id, parent_id),
            )
        reminder = self.reminder(int(cur.lastrowid or 0))
        assert reminder is not None
        return reminder

    def reminder(self, reminder_id: int) -> Reminder | None:
        row = self.conn.execute("SELECT * FROM reminders WHERE id = ?", (reminder_id,)).fetchone()
        return _row_to_reminder(row) if row else None

    def due_reminders(self, now: datetime) -> list[Reminder]:
        """Pending reminders whose time has come, oldest due first."""
        rows = self.conn.execute(
            "SELECT * FROM reminders WHERE status = 'pending' AND due_at <= ? ORDER BY due_at, id",
            (to_db(now),),
        )
        return [_row_to_reminder(r) for r in rows]

    def pending_reminders(self) -> list[Reminder]:
        """Reminders still to fire, soonest first."""
        rows = self.conn.execute(
            "SELECT * FROM reminders WHERE status = 'pending' ORDER BY due_at, id"
        )
        return [_row_to_reminder(r) for r in rows]

    def fired_reminders(self, since: datetime) -> list[Reminder]:
        """Reminders sent since `since` and not answered yet, the latest first."""
        rows = self.conn.execute(
            "SELECT * FROM reminders WHERE status = 'fired' AND fired_at >= ?"
            " ORDER BY fired_at DESC, id DESC",
            (to_db(since),),
        )
        return [_row_to_reminder(r) for r in rows]

    def mark_reminder_fired(self, reminder_id: int, now: datetime) -> None:
        self.conn.execute(
            "UPDATE reminders SET status = 'fired', fired_at = ?"
            " WHERE id = ? AND status = 'pending'",
            (to_db(now), reminder_id),
        )

    def close_reminder(self, reminder_id: int, status: ReminderStatus, now: datetime) -> bool:
        """End a pending or fired reminder; False when it had ended already."""
        cur = self.conn.execute(
            "UPDATE reminders SET status = ?, closed_at = ? WHERE id = ?"
            " AND status IN ('pending', 'fired')",
            (status, to_db(now), reminder_id),
        )
        return cur.rowcount > 0

    def last_outbound(self, since: datetime) -> StoredMessage | None:
        """The last message the bot sent, if it sent one since `since`."""
        row = self.conn.execute(
            "SELECT id, direction, at, text FROM messages WHERE direction = 'out' AND at >= ?"
            " ORDER BY id DESC LIMIT 1",
            (to_db(since),),
        ).fetchone()
        if row is None:
            return None
        return StoredMessage(int(row["id"]), row["direction"], from_db(row["at"]), row["text"])


def _row_to_reminder(row: sqlite3.Row) -> Reminder:
    return Reminder(
        id=int(row["id"]),
        subject=row["subject"],
        due_at=from_db(row["due_at"]),
        status=cast(ReminderStatus, row["status"]),
        created_at=from_db(row["created_at"]),
        said=row["said"],
        fired_at=_opt_ts(row["fired_at"]),
        parent_id=row["parent_id"],
    )


def _row_to_nudge(row: sqlite3.Row) -> NudgeRecord:
    snooze = row["snooze_until"]
    return NudgeRecord(
        item_id=int(row["item_id"]),
        kind=cast(NudgeKind, row["kind"]),
        day=date.fromisoformat(row["day"]),
        response=cast(NudgeResponse | None, row["response"]),
        snooze_until=date.fromisoformat(snooze) if snooze else None,
    )
