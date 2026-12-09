"""Push a to-do into the brain from another project: `python -m second_brain.inbound`.

It files like a dump, deterministically (no Claude call): into the named project, and so its
area, and it shows up in the day's plan and the table like anything the captain dumped.
It writes straight to the SQLite file at SB_DB_PATH (WAL mode, so it is safe while the bot
runs) and needs only SB_DB_PATH and SB_TZ from the same .env as the bot.

    python -m second_brain.inbound "Follow up on the X listing" \\
        --project company --source shankhanadha --key listing-42 --due 2026-12-20

`--key` is the caller's own id for the to-do: pushing the same source and key again files
nothing new, so a caller may retry freely. Prints one JSON line; exit status 2 on bad input.
"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime
from typing import cast

from second_brain.config import load_store_config
from second_brain.core.model import (
    DEFAULT_ENERGY,
    DEFAULT_ESTIMATE,
    DEFAULT_PRIORITY,
    ENERGIES,
    Energy,
    round_estimate,
)
from second_brain.store.db import connect, migrate
from second_brain.store.repo import Store

_SOURCE = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


class InboundError(ValueError):
    """The pushed to-do cannot be filed as given."""


@dataclass(frozen=True)
class Inbound:
    title: str
    source: str
    project: str = "inbox"
    key: str | None = None
    priority: int | None = None
    due: date | None = None
    estimate_min: int | None = None
    energy: Energy | None = None
    notes: str | None = None


@dataclass(frozen=True)
class Filed:
    item_id: int
    created: bool
    project: str
    area: str | None


def push_todo(store: Store, todo: Inbound, now: datetime) -> Filed:
    """File `todo`, or return the item already filed for the same source and key."""
    title = todo.title.strip()
    if not title:
        raise InboundError("title is empty")
    if not _SOURCE.match(todo.source):
        raise InboundError("source must be lowercase letters, digits and dashes")
    if todo.priority is not None and todo.priority not in (1, 2, 3, 4):
        raise InboundError("priority must be 1-4")
    if todo.key:
        existing = store.item_by_external_key(todo.source, todo.key)
        if existing is not None:
            return Filed(existing.id, False, existing.project_slug, existing.area_slug)
    project = store.project_by_slug(todo.project)
    if project is None or project.status != "active":
        active = ", ".join(p.slug for p in store.projects(active_only=True))
        raise InboundError(f"no active project {todo.project!r}; active: {active}")
    try:
        item_id = _file(store, todo, title, project.id, now)
    except sqlite3.IntegrityError:
        # Another push with the same source and key won the race: that one is the filing.
        existing = store.item_by_external_key(todo.source, todo.key) if todo.key else None
        if existing is None:
            raise
        return Filed(existing.id, False, existing.project_slug, existing.area_slug)
    return Filed(item_id, True, project.slug, project.area_slug)


def _file(store: Store, todo: Inbound, title: str, project_id: int, now: datetime) -> int:
    with store.tx():
        op = store.record_message(
            "in",
            f"[inbound:{todo.source}] {title}",
            now,
            parsed_intent={"intent": "dump", "source": todo.source, "key": todo.key},
        )
        return store.create_item(
            title=title,
            project_id=project_id,
            priority=todo.priority or DEFAULT_PRIORITY,
            estimate_min=round_estimate(todo.estimate_min or DEFAULT_ESTIMATE),
            energy=todo.energy or DEFAULT_ENERGY,
            soft_deadline=todo.due,
            tag_confidence=1.0,
            source_message_id=op,
            now=now,
            op=op,
            origin=todo.source,
            external_key=todo.key,
            notes=todo.notes,
            undoable=False,  # the captain's "undo" never reaches another project's push
        )


def _parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m second_brain.inbound",
        description="Push a to-do into the second brain from another project.",
    )
    p.add_argument("title", help="what to do, as a short imperative")
    p.add_argument("--source", required=True, help="the pushing project, e.g. shankhanadha")
    p.add_argument("--project", default="inbox", help="project slug (its area comes with it)")
    p.add_argument("--key", help="the caller's id for this to-do; a repeat push files nothing")
    p.add_argument("--priority", type=int, choices=(1, 2, 3, 4))
    p.add_argument("--due", type=date.fromisoformat, help="soft deadline, YYYY-MM-DD")
    p.add_argument("--estimate", type=int, help="minutes; rounded up to 15/30/60/120/240")
    p.add_argument("--energy", choices=ENERGIES)
    p.add_argument("--notes")
    return p


def main(argv: Sequence[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    config = load_store_config()
    conn = connect(config.db_path)
    try:
        migrate(conn)
        store = Store(conn, config.tz)
        todo = Inbound(
            title=args.title,
            source=args.source,
            project=args.project.lower(),
            key=args.key,
            priority=args.priority,
            due=args.due,
            estimate_min=args.estimate,
            energy=cast(Energy | None, args.energy),
            notes=args.notes,
        )
        try:
            filed = push_todo(store, todo, datetime.now(config.tz))
        except InboundError as exc:
            print(json.dumps({"error": str(exc)}), file=sys.stderr)
            return 2
    finally:
        conn.close()
    print(
        json.dumps(
            {
                "item_id": filed.item_id,
                "created": filed.created,
                "project": filed.project,
                "area": filed.area,
            }
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
