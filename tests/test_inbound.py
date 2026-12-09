"""To-dos pushed in by other projects: filed like a dump, once per key, shown in the plan."""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from second_brain.bot.dispatch import Dispatcher
from second_brain.inbound import Inbound, InboundError, main, push_todo
from second_brain.store.db import connect, migrate
from second_brain.store.repo import Store
from tests.conftest import IST, NOW


def test_a_pushed_todo_files_into_its_project_and_area(store: Store) -> None:
    filed = push_todo(
        store,
        Inbound(
            "Follow up on the X listing",
            "shankhanadha",
            "company",
            key="listing-42",
            priority=2,
            due=date(2026, 11, 20),
            estimate_min=20,
            energy="social",
        ),
        NOW,
    )
    assert (filed.created, filed.project, filed.area) == (True, "company", "income")
    item = store.get_item(filed.item_id)
    assert item is not None
    assert (item.title, item.origin, item.priority, item.estimate_min, item.energy) == (
        "Follow up on the X listing",
        "shankhanadha",
        2,
        30,
        "social",
    )
    assert item.soft_deadline == date(2026, 11, 20)
    msg = store.conn.execute("SELECT text FROM messages").fetchone()[0]
    assert msg == "[inbound:shankhanadha] Follow up on the X listing"


def test_the_same_key_files_once(store: Store) -> None:
    todo = Inbound("Renew Y", "showcase", "company", key="renew-y")
    first = push_todo(store, todo, NOW)
    again = push_todo(store, todo, NOW)
    assert (again.item_id, again.created) == (first.item_id, False)
    other_source = push_todo(store, Inbound("Renew Y", "elsewhere", "company", key="renew-y"), NOW)
    assert other_source.created and other_source.item_id != first.item_id
    no_key = [push_todo(store, Inbound("Ping", "showcase"), NOW) for _ in range(2)]
    assert no_key[0].item_id != no_key[1].item_id and no_key[0].project == "inbox"


@pytest.mark.parametrize(
    ("todo", "error"),
    [
        (Inbound(" ", "showcase"), "title is empty"),
        (Inbound("x", "Show Case"), "source must be"),
        (Inbound("x", "showcase", "nope"), "no active project 'nope'"),
        (Inbound("x", "showcase", "bar"), "no active project 'bar'"),  # parked
        (Inbound("x", "showcase", priority=9), "priority must be 1-4"),
    ],
)
def test_bad_pushes_are_refused(store: Store, todo: Inbound, error: str) -> None:
    with pytest.raises(InboundError, match=error):
        push_todo(store, todo, NOW)
    assert store.open_items() == []


async def test_a_pushed_todo_shows_in_the_day_plan(day_bot: Dispatcher, store: Store) -> None:
    push_todo(store, Inbound("Follow up on the X listing", "shankhanadha", "company"), NOW)
    [reply] = await day_bot.handle_text("what's on my table")
    assert "Follow up on the X listing · company · light · 30m · P3 · from shankhanadha" in (
        reply.text
    )


async def test_the_captain_undo_never_removes_a_pushed_todo(bot: Dispatcher, store: Store) -> None:
    push_todo(store, Inbound("Follow up", "shankhanadha", "company"), NOW)
    [reply] = await bot.handle_text("undo")
    assert reply.text == "Nothing to undo from the last 10 minutes."


def test_cli_files_and_prints_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    db = tmp_path / "sb.sqlite"
    monkeypatch.setenv("SB_DB_PATH", str(db))
    monkeypatch.setenv("SB_TZ", "Asia/Kolkata")
    args = ["Renew the Y licence", "--source", "showcase", "--project", "company", "--key", "y"]
    assert main([*args, "--due", "2026-12-20", "--priority", "2"]) == 0
    assert json.loads(capsys.readouterr().out) == {
        "item_id": 1,
        "created": True,
        "project": "company",
        "area": "income",
    }
    assert main(args) == 0
    assert json.loads(capsys.readouterr().out)["created"] is False
    assert main(["x", "--source", "showcase", "--project", "nope"]) == 2
    assert "no active project" in capsys.readouterr().err
    conn = connect(db)
    migrate(conn)
    item = Store(conn, IST).get_item(1)
    assert item is not None and item.soft_deadline == date(2026, 12, 20)
    conn.close()
