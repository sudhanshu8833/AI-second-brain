"""The day's plan: rest, gentle and focus modes, the two-work-area cap, and the reasons."""

from __future__ import annotations

from datetime import timedelta

from second_brain.core.model import Area, Habit, Item, Mood
from second_brain.core.morning import DayPlan, plan_day
from tests.conftest import NOW, TODAY, make_item

AREAS = [
    Area(1, "income", "Income engines", "work", 1),
    Area(2, "investments", "Investments", "work", 2),
    Area(3, "self", "Self & lifestyle", "daily", 3),
    Area(4, "skills", "Skills", "work", 4),
]
HABITS = [Habit(1, "workout", "Workout", "physique"), Habit(2, "steps", "Step count", "physique")]


def item(item_id: int, area: str | None, priority: int = 3, **kw: object) -> Item:
    kind = None if area is None else ("daily" if area == "self" else "work")
    base = make_item(item_id, title=f"task {item_id}", priority=priority, **kw)  # type: ignore[arg-type]
    return Item(**{**base.__dict__, "area_slug": area, "area_kind": kind})


def plan(items: list[Item], **kw: object) -> DayPlan:
    args: dict[str, object] = {
        "items": items,
        "habits": HABITS,
        "habits_done": set(),
        "areas": AREAS,
        "mood": None,
        "rest_day": False,
        "now": NOW,
        "today": TODAY,
    }
    args.update(kw)
    return plan_day(**args)  # type: ignore[arg-type]


def test_focus_takes_three_tasks_from_at_most_two_work_areas() -> None:
    items = [
        item(1, "income", priority=1),
        item(2, "skills", priority=1),
        item(3, "investments", priority=1),  # third area: held back despite P1
        item(4, "income", priority=2),
        item(5, "skills", priority=3),
    ]
    p = plan(items)
    assert p.mode == "focus"
    assert [t.item.id for t in p.tasks] == [1, 2, 4]
    assert p.work_areas == ["income", "skills"]
    assert p.held_back == ["investments"]
    assert any("Held back: Investments" in w for w in p.why)
    assert p.tasks[0].reasons == []  # priority is already a tag on the line


def test_reasons_say_why_beyond_the_tags() -> None:
    doing = item(1, "income", status="doing", soft_deadline=TODAY + timedelta(days=1))
    stale = item(2, "skills", priority=1, touched_days_ago=10)
    p = plan([doing, stale], assigned_this_week={2})
    reasons = {t.item.id: t.reasons for t in p.tasks}
    assert reasons == {1: ["in progress", "Thu"], 2: ["on this week", "untouched 10d"]}


def test_habits_run_every_day_outside_the_cap_and_drop_off_once_done() -> None:
    items = [item(1, "income"), item(2, "skills"), item(3, "investments"), item(4, "income")]
    p = plan(items, habits_done={1})
    assert [h.slug for h in p.habits] == ["steps"]
    assert len(p.tasks) == 3


def test_one_lifestyle_item_rides_along_uncapped() -> None:
    items = [item(1, "self", priority=1), item(2, "self"), item(3, "income"), item(4, "skills")]
    p = plan(items)
    assert [x.item.id for x in p.lifestyle] == [1]
    assert [t.item.id for t in p.tasks] == [3, 4]
    assert [i.id for i in p.numbered()] == [1, 3, 4]


def test_items_with_no_area_fill_slots_without_using_an_area() -> None:
    due = TODAY + timedelta(days=1)
    items = [
        item(1, None, priority=1, soft_deadline=due),  # life-admin chore
        item(2, "income", priority=2),
        item(3, "skills", priority=2),
        item(4, "investments", priority=2),
    ]
    p = plan(items)
    assert [t.item.id for t in p.tasks] == [1, 2, 3]
    assert p.work_areas == ["income", "skills"]


def test_rest_day_gives_no_work() -> None:
    p = plan([item(1, "income", priority=1)], rest_day=True)
    assert (p.mode, p.tasks, p.lifestyle) == ("rest", [], [])
    assert [h.slug for h in p.habits] == ["workout", "steps"]


def test_a_low_mood_gets_a_slow_start_with_one_tiny_win() -> None:
    items = [
        item(1, "income", priority=1, estimate_min=120),  # top ranked, but not tiny
        item(2, "skills", priority=2, estimate_min=60),
        item(3, "income", estimate_min=30, energy="admin"),
        item(4, "skills", estimate_min=15, energy="social"),
    ]
    p = plan(items, mood=Mood("light", None, NOW))
    assert p.mode == "gentle"
    assert [t.item.id for t in p.tasks] == [3]
    assert (p.work_areas, p.lifestyle) == ([], [])


def test_mood_filters_the_work() -> None:
    items = [item(1, "income", priority=1, energy="deep"), item(2, "skills", energy="admin")]
    p = plan(items, mood=Mood("admin", None, NOW))
    assert [t.item.id for t in p.tasks] == [2]


def test_plan_is_deterministic_and_stores_its_reasons() -> None:
    items = [item(i, "income" if i % 2 else "skills", priority=1 + i % 3) for i in range(1, 9)]
    a, b = plan(items), plan(list(reversed(items)))
    assert [t.item.id for t in a.tasks] == [t.item.id for t in b.tasks]
    payload = a.to_payload()
    assert payload["work_areas"] == a.work_areas
    assert payload["tasks"][0]["item_id"] == a.tasks[0].item.id
    assert "priority" in payload["tasks"][0]["terms"]


def test_done_and_parked_projects_stay_off_the_plan() -> None:
    items = [
        item(1, "income", status="done", done_at=NOW),
        item(2, "income", project_active=False),
        item(3, "income"),
    ]
    assert [t.item.id for t in plan(items).tasks] == [3]


def test_reasons_mention_where_a_pushed_todo_came_from() -> None:
    pushed = Item(**{**item(1, "income").__dict__, "origin": "shankhanadha"})
    assert plan([pushed]).tasks[0].reasons == ["from shankhanadha"]
