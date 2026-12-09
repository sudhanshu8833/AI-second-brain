"""Domain dataclasses and the fixed vocabularies from the design plan."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal

Energy = Literal["deep", "light", "admin", "social"]
Status = Literal["table", "doing", "done", "dropped"]
AreaKind = Literal["work", "daily"]

ENERGIES: tuple[Energy, ...] = ("deep", "light", "admin", "social")
ESTIMATE_BUCKETS: tuple[int, ...] = (15, 30, 60, 120, 240)
PRIORITIES: tuple[int, ...] = (1, 2, 3, 4)
DEFAULT_PRIORITY = 3
DEFAULT_ESTIMATE = 30
DEFAULT_ENERGY: Energy = "light"
CONFIDENCE_THRESHOLD = 0.8
MOOD_TTL_HOURS = 3
SLICE_TTL_MINUTES = 30
UNDO_WINDOW_MINUTES = 10
SYSTEM_PROJECTS: tuple[str, ...] = ("inbox", "life-admin")

# Which item energies a mood may see (plan section 3). Deep items need a deep mood;
# a light mood sees light, admin and social; admin sees admin; social sees social and admin.
MOOD_ALLOWS: dict[Energy, frozenset[Energy]] = {
    "deep": frozenset(ENERGIES),
    "light": frozenset({"light", "admin", "social"}),
    "admin": frozenset({"admin"}),
    "social": frozenset({"social", "admin"}),
}

# Synonyms the parser is given for each mood (plan section 3).
ENERGY_SYNONYMS: dict[Energy, tuple[str, ...]] = {
    "deep": ("deep", "focused", "fresh", "morning brain", "in the zone"),
    "light": ("light", "low energy", "meh", "tired", "half-brain", "evening", "fried"),
    "admin": ("admin", "chores", "boring stuff", "errands"),
    "social": ("social", "calls", "people mode", "chatty"),
}

# Expected touch cadence in days per priority (plan section 1.3, settings.cadence_days default).
CADENCE_DAYS: dict[int, float] = {1: 2.0, 2: 7.0, 3: 21.0, 4: 60.0}


@dataclass(frozen=True)
class Project:
    id: int
    slug: str
    title: str
    importance: int
    status: str
    keywords: tuple[str, ...]
    is_system: bool
    area_slug: str | None = None


@dataclass(frozen=True)
class Area:
    """One of the captain's four focus areas. 'daily' runs every day outside the work cap."""

    id: int
    slug: str
    title: str
    kind: AreaKind
    position: int


@dataclass(frozen=True)
class Habit:
    id: int
    slug: str
    title: str
    project_slug: str


@dataclass(frozen=True)
class Item:
    id: int
    title: str
    project_id: int
    project_slug: str
    project_importance: int
    priority: int
    estimate_min: int
    energy: Energy
    status: Status
    soft_deadline: date | None
    created_at: datetime
    last_touched_at: datetime
    started_at: datetime | None
    done_at: datetime | None
    surfaced_count: int
    project_active: bool = True
    area_slug: str | None = None
    area_kind: AreaKind | None = None
    origin: str | None = None


@dataclass(frozen=True)
class Mood:
    energy: Energy
    minutes_available: int | None
    at: datetime
    said: str | None = None  # the captain's own words, when he typed it


def round_estimate(minutes: int) -> int:
    """Round a minute count up to the nearest estimate bucket, capped at the largest."""
    for bucket in ESTIMATE_BUCKETS:
        if minutes <= bucket:
            return bucket
    return ESTIMATE_BUCKETS[-1]


def item_importance(priority: int, project_importance: int) -> int:
    """Derived importance, never stored: (5 - priority) * project importance, range 1..20."""
    return (5 - priority) * project_importance
