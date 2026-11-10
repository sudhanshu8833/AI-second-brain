from __future__ import annotations

import math

from second_brain.core.forgotten import forgotten_score, is_forgotten, staleness
from tests.conftest import NOW, make_item


def test_plan_worked_example_p2_in_important_project_is_flagged() -> None:
    item = make_item(priority=2, project_importance=5, touched_days_ago=14)
    assert staleness(item, NOW) == 2.0
    assert math.isclose(forgotten_score(item, NOW), 15 * math.log(3))
    assert round(forgotten_score(item, NOW), 1) == 16.5
    assert is_forgotten(item, NOW)


def test_plan_worked_example_old_someday_item_is_not_flagged() -> None:
    item = make_item(priority=4, project_importance=2, touched_days_ago=60)
    assert staleness(item, NOW) == 1.0
    assert round(forgotten_score(item, NOW), 1) == 1.4
    assert not is_forgotten(item, NOW)


def test_fresh_important_item_is_not_flagged() -> None:
    item = make_item(priority=1, project_importance=5, touched_days_ago=1)
    assert staleness(item, NOW) == 0.5
    assert not is_forgotten(item, NOW)


def test_importance_threshold_is_eight() -> None:
    # P3 in an importance-4 project: (5-3)*4 = 8, stale -> flagged; importance-3 -> 6, not.
    assert is_forgotten(make_item(priority=3, project_importance=4, touched_days_ago=21), NOW)
    assert not is_forgotten(make_item(priority=3, project_importance=3, touched_days_ago=40), NOW)


def test_shown_three_times_never_picked_is_flagged_even_when_fresh() -> None:
    assert is_forgotten(make_item(priority=4, project_importance=1, surfaced_count=3), NOW)
    assert not is_forgotten(make_item(priority=4, project_importance=1, surfaced_count=2), NOW)
    # Being in progress means it was picked: the skip rule applies only to the table.
    doing = make_item(priority=4, project_importance=1, surfaced_count=5, status="doing")
    assert not is_forgotten(doing, NOW)


def test_closed_items_are_never_forgotten() -> None:
    for status in ("done", "dropped"):
        item = make_item(priority=1, project_importance=5, touched_days_ago=99, status=status)
        assert not is_forgotten(item, NOW)


def test_score_is_zero_when_just_touched() -> None:
    assert forgotten_score(make_item(priority=1, project_importance=5), NOW) == 0.0
