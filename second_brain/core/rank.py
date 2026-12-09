"""Filter, score and compose an Ask slice (plan section 2.5).

Deterministic and tunable; the model never ranks.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime

from second_brain.core.forgotten import days_since, forgotten_score, staleness
from second_brain.core.model import ESTIMATE_BUCKETS, MOOD_ALLOWS, Energy, Item
from second_brain.core.timeutil import short_day

SLICE_SIZE = 5
QUICK_WIN_MAX_MIN = 15
QUICK_WIN_MIN_WINDOW = 30
OVERDUE_DEADLINE_TERM = 1.5


@dataclass(frozen=True)
class RankWeights:
    """Default weights from the plan; tunable from Telegram in a later slice."""

    priority: float = 3.0
    deadline: float = 2.0
    week: float = 1.5
    forgotten: float = 1.0
    continuity: float = 1.0
    project: float = 0.5
    fit: float = 0.5
    skipped: float = 0.5


DEFAULT_WEIGHTS = RankWeights()


@dataclass(frozen=True)
class AskFilter:
    mood_energy: Energy | None = None
    minutes_available: int | None = None
    project_slug: str | None = None
    area_slug: str | None = None

    def scopes(self, item: Item) -> bool:
        """Is `item` inside the project and area this filter is scoped to?"""
        return (self.project_slug is None or item.project_slug == self.project_slug) and (
            self.area_slug is None or item.area_slug == self.area_slug
        )


@dataclass(frozen=True)
class Scored:
    item: Item
    score: float
    terms: dict[str, float]


@dataclass(frozen=True)
class Slice:
    """What one Ask shows. `ranked` is the full ordered survivor list; `shown` is the page."""

    doing: list[Item]
    ranked: list[Scored]
    shown: list[Scored]
    quick_win: Scored | None
    stretch: Scored | None
    hidden_energies: frozenset[Energy] = field(default_factory=frozenset)


def deadline_term(deadline: date | None, today: date) -> float:
    """1 / (1 + days to the soft deadline), 0 with none, 1.5 once overdue."""
    if deadline is None:
        return 0.0
    days = (deadline - today).days
    if days < 0:
        return OVERDUE_DEADLINE_TERM
    return 1.0 / (1.0 + days)


def score_item(
    item: Item,
    now: datetime,
    today: date,
    minutes_available: int | None,
    assigned_this_week: Collection[int],
    weights: RankWeights = DEFAULT_WEIGHTS,
) -> Scored:
    fits_well = minutes_available is None or item.estimate_min <= minutes_available * 0.8
    fit = 1.0 if fits_well else 0.5
    terms = {
        "priority": (5 - item.priority) / 4,
        "deadline": deadline_term(item.soft_deadline, today),
        "week": 1.0 if item.id in assigned_this_week else 0.0,
        "forgotten": min(forgotten_score(item, now) / 15.0, 1.0),
        "continuity": 1.0 if item.status == "doing" else 0.0,
        "project": item.project_importance / 5,
        "fit": fit,
        "skipped": min(item.surfaced_count / 5, 1.0),
    }
    score = (
        weights.priority * terms["priority"]
        + weights.deadline * terms["deadline"]
        + weights.week * terms["week"]
        + weights.forgotten * terms["forgotten"]
        + weights.continuity * terms["continuity"]
        + weights.project * terms["project"]
        + weights.fit * terms["fit"]
        - weights.skipped * terms["skipped"]
    )
    return Scored(item=item, score=score, terms=terms)


def _energy_ok(item: Item, mood: Energy | None) -> bool:
    return mood is None or item.energy in MOOD_ALLOWS[mood]


def _next_bucket(minutes: int) -> int | None:
    for bucket in ESTIMATE_BUCKETS:
        if bucket > minutes:
            return bucket
    return None


def _order(scored: list[Scored]) -> list[Scored]:
    # Ties break toward the older item so the order is stable across asks.
    return sorted(scored, key=lambda s: (-s.score, s.item.id))


def compose_slice(
    items: Sequence[Item],
    now: datetime,
    today: date,
    flt: AskFilter,
    assigned_this_week: Collection[int] = (),
    offset: int = 0,
    weights: RankWeights = DEFAULT_WEIGHTS,
) -> Slice:
    """Hard filter, score, then compose: doing first, top 5, a quick win and a stretch item.

    `offset` pages through the ranked list ("more"); doing items and wildcards show on
    page one only.
    """
    open_items = [
        i for i in items if i.status in ("table", "doing") and i.project_active and flt.scopes(i)
    ]
    doing = sorted(
        (i for i in open_items if i.status == "doing"),
        key=lambda i: (i.started_at or i.created_at, i.id),
    )
    minutes = flt.minutes_available

    def score(i: Item) -> Scored:
        return score_item(i, now, today, minutes, assigned_this_week, weights)

    table = [i for i in open_items if i.status == "table"]
    energy_ok = [i for i in table if _energy_ok(i, flt.mood_energy)]
    fits = [i for i in energy_ok if minutes is None or i.estimate_min <= minutes]
    ranked = _order([score(i) for i in fits])
    hidden = frozenset(i.energy for i in table if not _energy_ok(i, flt.mood_energy))

    shown = ranked[offset : offset + SLICE_SIZE]
    if offset:
        return Slice(
            doing=[],
            ranked=ranked,
            shown=shown,
            quick_win=None,
            stretch=None,
            hidden_energies=hidden,
        )

    shown_ids = {s.item.id for s in shown}
    quick_win = None
    if minutes is None or minutes > QUICK_WIN_MIN_WINDOW:
        quick_win = next(
            (
                s
                for s in ranked
                if s.item.id not in shown_ids and s.item.estimate_min <= QUICK_WIN_MAX_MIN
            ),
            None,
        )

    stretch = None
    if minutes is not None:
        bucket = _next_bucket(minutes)
        if bucket is not None:
            over = _order([score(i) for i in energy_ok if i.estimate_min == bucket])
            stretch = over[0] if over else None

    return Slice(
        doing=doing,
        ranked=ranked,
        shown=shown,
        quick_win=quick_win,
        stretch=stretch,
        hidden_energies=hidden,
    )


def explain(item: Item, now: datetime, today: date) -> list[str]:
    """Short reasons shown next to an item: the deadline, 'untouched 19d', 'shown 4x'."""
    reasons: list[str] = []
    if item.soft_deadline is not None:
        reasons.append(short_day(item.soft_deadline, today))
    if staleness(item, now) >= 1.0:
        reasons.append(f"untouched {int(days_since(item.last_touched_at, now))}d")
    if item.surfaced_count >= 3:
        reasons.append(f"shown {item.surfaced_count}x")
    return reasons
