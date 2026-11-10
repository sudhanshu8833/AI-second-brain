from __future__ import annotations

from datetime import timedelta

from second_brain.core.load import week_load
from second_brain.core.timeutil import week_bounds
from tests.conftest import IST, NOW, make_item

WEEK = "2026-W46"
START, END = week_bounds(WEEK, IST)


def test_week_bounds_are_monday_midnight_ist() -> None:
    assert START.isoformat() == "2026-11-08T18:30:00+00:00"
    assert (END - START).days == 7


def test_assigned_done_unplanned_and_carried() -> None:
    items = [
        make_item(1, project_slug="sh", estimate_min=60, status="done", done_at=NOW),
        make_item(2, project_slug="sh", estimate_min=120, status="table"),
        make_item(3, project_slug="sh", estimate_min=15, status="done", done_at=NOW),
        make_item(4, project_slug="life", estimate_min=30, status="doing"),
        make_item(
            5, project_slug="life", estimate_min=15, status="done", done_at=NOW - timedelta(days=10)
        ),
        make_item(6, project_slug="idle", estimate_min=30, status="table"),
    ]
    assigned = {
        1: frozenset({WEEK}),
        2: frozenset({WEEK, "2026-W45"}),
        4: frozenset({WEEK}),
        5: frozenset({"2026-W45"}),
    }
    loads = week_load(items, assigned, WEEK, START, END)

    sh = loads["sh"]
    assert (sh.assigned_n, sh.assigned_min) == (2, 180)
    assert (sh.done_n, sh.done_min) == (2, 75)
    assert sh.planned_done_min == 60
    assert sh.unplanned_done_min == 15  # item 3 snuck in
    assert sh.carried_n == 1  # item 2 still open

    life = loads["life"]
    assert (life.assigned_n, life.assigned_min, life.done_n, life.carried_n) == (1, 30, 0, 1)
    assert "idle" not in loads  # nothing assigned and nothing done


def test_done_at_bounds_are_start_inclusive_end_exclusive() -> None:
    items = [
        make_item(1, project_slug="p", status="done", done_at=START),
        make_item(2, project_slug="p", status="done", done_at=END),
        make_item(3, project_slug="p", status="done", done_at=END - timedelta(seconds=1)),
    ]
    loads = week_load(items, {}, WEEK, START, END)
    assert loads["p"].done_n == 2
    assert loads["p"].unplanned_done_min == 60
