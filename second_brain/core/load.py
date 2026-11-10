"""Weekly load per project: assigned vs done (plan section 1.2). Pure functions."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime

from second_brain.core.model import Item


@dataclass
class ProjectLoad:
    project_slug: str
    assigned_n: int = 0
    assigned_min: int = 0
    done_n: int = 0
    done_min: int = 0
    planned_done_min: int = 0
    carried_n: int = 0

    @property
    def unplanned_done_min(self) -> int:
        """Done work that was not assigned to the week: it 'snuck in'."""
        return self.done_min - self.planned_done_min


def week_load(
    items: Iterable[Item],
    assigned_weeks: Mapping[int, frozenset[str]],
    week: str,
    week_start: datetime,
    week_end: datetime,
) -> dict[str, ProjectLoad]:
    """Load for one ISO week.

    `assigned_weeks` maps item id to the ISO weeks it was assigned to (item_weeks).
    `week_start`/`week_end` are the UTC bounds of `week`, end exclusive.
    `carried_n` counts assigned items still open; read at week end it is the carryover.
    """
    loads: dict[str, ProjectLoad] = {}
    for item in items:
        load = loads.setdefault(item.project_slug, ProjectLoad(item.project_slug))
        assigned = week in assigned_weeks.get(item.id, frozenset())
        done_in_week = item.done_at is not None and week_start <= item.done_at < week_end
        if assigned:
            load.assigned_n += 1
            load.assigned_min += item.estimate_min
            if item.status in ("table", "doing"):
                load.carried_n += 1
        if done_in_week:
            load.done_n += 1
            load.done_min += item.estimate_min
            if assigned:
                load.planned_done_min += item.estimate_min
    return {slug: load for slug, load in loads.items() if load.assigned_n or load.done_n}
