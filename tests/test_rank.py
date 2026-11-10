from __future__ import annotations

import math
from datetime import timedelta

from second_brain.core.rank import (
    AskFilter,
    compose_slice,
    deadline_term,
    explain,
    score_item,
)
from tests.conftest import NOW, TODAY, make_item


def ids(scored: list) -> list[int]:  # type: ignore[type-arg]
    return [s.item.id for s in scored]


def test_deadline_term() -> None:
    assert deadline_term(None, TODAY) == 0.0
    assert deadline_term(TODAY, TODAY) == 1.0
    assert deadline_term(TODAY + timedelta(days=2), TODAY) == 1 / 3
    assert deadline_term(TODAY - timedelta(days=1), TODAY) == 1.5


def test_score_matches_the_plan_formula() -> None:
    item = make_item(
        priority=2,
        project_importance=4,
        estimate_min=60,
        soft_deadline=TODAY + timedelta(days=1),
        surfaced_count=2,
        touched_days_ago=14,
    )
    s = score_item(item, NOW, TODAY, minutes_available=60, assigned_this_week={1})
    forgotten = min(12 * math.log(3) / 15, 1.0)
    expected = (
        3.0 * 0.75
        + 2.0 * 0.5
        + 1.5 * 1
        + 1.0 * forgotten
        + 1.0 * 0
        + 0.5 * 0.8
        + 0.5 * 0.5
        - 0.5 * 0.4
    )
    assert math.isclose(s.score, expected)
    assert s.terms["fit"] == 0.5  # 60 > 60 * 0.8: might not finish


def test_deadline_today_outranks_an_undated_p1() -> None:
    # P3 due today: 3*0.5 + 2*1.0 = 3.5 beats P1 with no deadline: 3*1.0 = 3.0.
    items = [
        make_item(1, priority=3),
        make_item(2, priority=1),
        make_item(3, priority=3, soft_deadline=TODAY),
        make_item(4, priority=4),
    ]
    sl = compose_slice(items, NOW, TODAY, AskFilter())
    assert ids(sl.shown) == [3, 2, 1, 4]


def test_doing_items_come_first_unranked_and_are_kept_regardless_of_mood() -> None:
    later = NOW - timedelta(hours=1)
    items = [
        make_item(1, energy="deep", status="doing", started_at=later),
        make_item(2, energy="deep", status="doing", started_at=later - timedelta(hours=1)),
        make_item(3, energy="light", priority=1),
    ]
    sl = compose_slice(items, NOW, TODAY, AskFilter(mood_energy="light"))
    assert [i.id for i in sl.doing] == [2, 1]
    assert ids(sl.shown) == [3]


def test_light_mood_hides_deep_items() -> None:
    items = [
        make_item(1, energy="deep", priority=1),
        make_item(2, energy="light"),
        make_item(3, energy="admin"),
        make_item(4, energy="social"),
    ]
    sl = compose_slice(items, NOW, TODAY, AskFilter(mood_energy="light"))
    assert sorted(ids(sl.shown)) == [2, 3, 4]
    assert sl.hidden_energies == frozenset({"deep"})


def test_admin_mood_sees_only_admin_and_social_sees_social_and_admin() -> None:
    items = [
        make_item(1, energy="deep"),
        make_item(2, energy="light"),
        make_item(3, energy="admin"),
        make_item(4, energy="social"),
    ]
    assert ids(compose_slice(items, NOW, TODAY, AskFilter(mood_energy="admin")).shown) == [3]
    social = compose_slice(items, NOW, TODAY, AskFilter(mood_energy="social"))
    assert sorted(ids(social.shown)) == [3, 4]
    deep = compose_slice(items, NOW, TODAY, AskFilter(mood_energy="deep"))
    assert sorted(ids(deep.shown)) == [1, 2, 3, 4]


def test_time_window_filters_and_offers_one_stretch_item() -> None:
    items = [
        make_item(1, estimate_min=30),
        make_item(2, estimate_min=60, priority=2),
        make_item(3, estimate_min=60, priority=1),
        make_item(4, estimate_min=120, priority=1),
    ]
    sl = compose_slice(items, NOW, TODAY, AskFilter(minutes_available=30))
    assert ids(sl.shown) == [1]
    assert sl.stretch is not None and sl.stretch.item.id == 3  # next bucket up, best score
    assert sl.quick_win is None  # a 30-minute window is itself the quick list


def test_quick_win_only_with_no_window_or_a_long_one() -> None:
    items = [make_item(i, priority=1, estimate_min=60) for i in range(1, 6)]
    items.append(make_item(9, priority=4, estimate_min=15))
    open_ask = compose_slice(items, NOW, TODAY, AskFilter())
    assert open_ask.quick_win is not None and open_ask.quick_win.item.id == 9
    long_window = compose_slice(items, NOW, TODAY, AskFilter(minutes_available=120))
    assert long_window.quick_win is not None
    assert compose_slice(items, NOW, TODAY, AskFilter(minutes_available=15)).quick_win is None


def test_quick_win_not_repeated_when_already_shown() -> None:
    items = [make_item(1, estimate_min=15, priority=1)]
    sl = compose_slice(items, NOW, TODAY, AskFilter())
    assert ids(sl.shown) == [1]
    assert sl.quick_win is None


def test_more_pages_through_the_ranked_list() -> None:
    items = [make_item(i, priority=1 + (i % 4)) for i in range(1, 13)]
    first = compose_slice(items, NOW, TODAY, AskFilter())
    second = compose_slice(items, NOW, TODAY, AskFilter(), offset=5)
    assert len(first.shown) == 5
    assert ids(second.shown) == ids(first.ranked[5:10])
    assert second.doing == [] and second.quick_win is None and second.stretch is None


def test_project_filter_and_inactive_projects() -> None:
    items = [
        make_item(1, project_slug="a"),
        make_item(2, project_slug="b"),
        make_item(3, project_slug="a", project_active=False),
    ]
    assert ids(compose_slice(items, NOW, TODAY, AskFilter(project_slug="a")).shown) == [1]
    assert ids(compose_slice(items, NOW, TODAY, AskFilter()).shown) == [1, 2]


def test_closed_items_never_show() -> None:
    items = [make_item(1, status="done"), make_item(2, status="dropped"), make_item(3)]
    assert ids(compose_slice(items, NOW, TODAY, AskFilter()).shown) == [3]


def test_week_assignment_and_skips_move_items() -> None:
    items = [make_item(1), make_item(2)]
    assigned = compose_slice(items, NOW, TODAY, AskFilter(), assigned_this_week={2})
    assert ids(assigned.shown) == [2, 1]
    skipped = [make_item(1, surfaced_count=5), make_item(2)]
    assert ids(compose_slice(skipped, NOW, TODAY, AskFilter()).shown) == [2, 1]


def test_ties_break_toward_the_older_item() -> None:
    items = [make_item(7), make_item(3), make_item(5)]
    assert ids(compose_slice(items, NOW, TODAY, AskFilter()).shown) == [3, 5, 7]


def test_explanations() -> None:
    item = make_item(
        priority=2, soft_deadline=TODAY + timedelta(days=2), touched_days_ago=19, surfaced_count=4
    )
    assert explain(item, NOW, TODAY) == ["Fri", "untouched 19d", "shown 4x"]
    assert explain(make_item(), NOW, TODAY) == []
