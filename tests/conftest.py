from __future__ import annotations

import random
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import pytest

from second_brain.bot.brain import Brain
from second_brain.bot.budget import BudgetExhaustedError
from second_brain.bot.claude import FixtureParser, VoiceError
from second_brain.bot.dispatch import Dispatcher
from second_brain.core.model import Energy, Item, Status
from second_brain.core.voice import Purpose, Speech, Utterance
from second_brain.store.db import connect, migrate
from second_brain.store.repo import Store

IST = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 11, 11, 9, 14, tzinfo=IST)  # Wednesday, ISO week 2026-W46
TODAY = NOW.date()
FIXTURES = Path(__file__).parent / "fixtures" / "parse_fixtures.jsonl"


def make_item(
    item_id: int = 1,
    *,
    title: str = "thing",
    project_slug: str = "proj",
    project_importance: int = 3,
    priority: int = 3,
    estimate_min: int = 30,
    energy: Energy = "light",
    status: Status = "table",
    soft_deadline: date | None = None,
    touched_days_ago: float = 0.0,
    surfaced_count: int = 0,
    done_at: datetime | None = None,
    started_at: datetime | None = None,
    project_active: bool = True,
) -> Item:
    touched = NOW - timedelta(days=touched_days_ago)
    return Item(
        id=item_id,
        title=title,
        project_id=1,
        project_slug=project_slug,
        project_importance=project_importance,
        priority=priority,
        estimate_min=estimate_min,
        energy=energy,
        status=status,
        soft_deadline=soft_deadline,
        created_at=touched,
        last_touched_at=touched,
        started_at=started_at,
        done_at=done_at,
        surfaced_count=surfaced_count,
        project_active=project_active,
    )


@dataclass
class Clock:
    now: datetime = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kwargs: float) -> None:
        self.now = self.now + timedelta(**kwargs)


@pytest.fixture
def store(tmp_path: Path) -> Iterator[Store]:
    conn = connect(tmp_path / "sb.sqlite")
    migrate(conn)
    yield Store(conn, IST)
    conn.close()


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture
def parser() -> FixtureParser:
    return FixtureParser(FIXTURES)


def _dispatcher(
    store: Store, parser: FixtureParser, clock: Clock, brain: Brain | None = None
) -> Dispatcher:
    for slug, title, importance, kw in [
        ("shankhanadha", "Shankhanadha platform", 5, ["ssl", "otp", "pooling"]),
        ("coinova", "Coinova site", 3, ["landing"]),
        ("latency-labs", "Latency Labs", 3, ["landing"]),
        ("hft-prep", "HFT prep", 4, ["c++", "lock-free"]),
    ]:
        store.upsert_project(slug, title, importance, kw, NOW)
    return Dispatcher(store, parser, clock=clock, rng=random.Random(7), brain=brain)


VOICED: dict[Purpose, str] = {
    "talk": "Talk reply.",
    "morning": "Morning! Two things today.",
    "coach": "That sounds heavy. How did you sleep?",
    "evening": "Good day. How was it, in a word?",
    "nudge": "The RERA check is due tomorrow.",
    "review": "What a week. Three things closed.",
}


@dataclass
class FakeVoice:
    """Says a canned line per purpose and keeps every utterance it was asked to speak."""

    fail: Literal["budget", "error"] | None = None
    heard: list[Utterance] = field(default_factory=list)

    async def speak(self, utterance: Utterance) -> Speech:
        self.heard.append(utterance)
        if self.fail == "budget":
            raise BudgetExhaustedError("spent $20.00 of $20.00 this month")
        if self.fail == "error":
            raise VoiceError("stop_reason=refusal")
        return Speech(VOICED[utterance.purpose], "fake-model", {})

    @property
    def last(self) -> Utterance:
        return self.heard[-1]

    def last_purpose(self) -> str:
        return self.heard[-1].purpose


@pytest.fixture
def voice() -> FakeVoice:
    return FakeVoice()


@pytest.fixture
def alive(store: Store, parser: FixtureParser, clock: Clock, voice: FakeVoice) -> Dispatcher:
    """A bot with the brain, on a fresh day: talk is answered and the plan is voiced."""
    brain = Brain(store, voice, cap_usd=20.0, name="Sid")
    return _dispatcher(store, parser, clock, brain)


@pytest.fixture
def day_bot(store: Store, parser: FixtureParser, clock: Clock) -> Dispatcher:
    """A bot on a fresh day: the first plain ask gives the day's plan."""
    return _dispatcher(store, parser, clock)


@pytest.fixture
def bot(store: Store, parser: FixtureParser, clock: Clock) -> Dispatcher:
    """A bot whose day's plan was already shown today, so a plain ask gives the full table."""
    store.save_plan(TODAY, "focus", {"tasks": []}, NOW)
    return _dispatcher(store, parser, clock)
