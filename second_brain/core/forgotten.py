"""'Important but forgotten' (plan section 1.3). Being shown is not a touch; being picked is."""

from __future__ import annotations

import math
from datetime import datetime

from second_brain.core.model import CADENCE_DAYS, Item, item_importance

FLAG_STALENESS = 1.0
FLAG_IMPORTANCE = 8
FLAG_SURFACED = 3


def days_since(then: datetime, now: datetime) -> float:
    return max((now - then).total_seconds() / 86400.0, 0.0)


def staleness(item: Item, now: datetime, cadence: dict[int, float] = CADENCE_DAYS) -> float:
    """Days untouched divided by the expected touch cadence for the item's priority."""
    return days_since(item.last_touched_at, now) / cadence[item.priority]


def forgotten_score(item: Item, now: datetime, cadence: dict[int, float] = CADENCE_DAYS) -> float:
    """importance(item) * ln(1 + staleness).

    Soft deadlines are not forgetting; the ranking owns them.
    """
    importance = item_importance(item.priority, item.project_importance)
    return importance * math.log1p(staleness(item, now, cadence))


def is_forgotten(item: Item, now: datetime, cadence: dict[int, float] = CADENCE_DAYS) -> bool:
    """Flag rule: stale and important, or shown at least 3 times and never picked."""
    if item.status not in ("table", "doing"):
        return False
    importance = item_importance(item.priority, item.project_importance)
    if staleness(item, now, cadence) >= FLAG_STALENESS and importance >= FLAG_IMPORTANCE:
        return True
    return item.surfaced_count >= FLAG_SURFACED and item.status == "table"
