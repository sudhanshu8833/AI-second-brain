"""Opt-in live smoke against the real API: the parse schema, talk vs tasks, and the voice.

The fixture tests replay recorded parses and never send the schema, which is how a schema the
API rejects ("Schema is too complex") once shipped; and the fake voice never proves a real one
speaks. Run before changing the parse contract or the voice (costs a few cents):

    set -a; source ./.env; set +a; SB_LIVE_SMOKE=1 .venv/bin/pytest tests/test_live.py
"""

from __future__ import annotations

import os
from collections.abc import AsyncIterator
from datetime import datetime

import pytest
from anthropic import AsyncAnthropic

from second_brain.bot.brain import Brain
from second_brain.bot.budget import Budget
from second_brain.bot.claude import ClaudeParser, ClaudeVoice
from second_brain.bot.dispatch import Dispatcher
from second_brain.config import DEFAULT_MODEL_CHEAP, DEFAULT_MODEL_DEEP
from second_brain.core.parse import ParseContext, build_system_prompt, build_user_turn
from second_brain.store.repo import Store
from tests.conftest import Clock

CHEAP = os.environ.get("SB_MODEL_CHEAP") or DEFAULT_MODEL_CHEAP
DEEP = os.environ.get("SB_MODEL_DEEP") or DEFAULT_MODEL_DEEP

pytestmark = pytest.mark.skipif(
    os.environ.get("SB_LIVE_SMOKE") != "1" or not os.environ.get("ANTHROPIC_API_KEY"),
    reason="live smoke runs only with SB_LIVE_SMOKE=1 and ANTHROPIC_API_KEY",
)


@pytest.fixture
async def client() -> AsyncIterator[AsyncAnthropic]:
    """Closed inside the test's event loop, so no connection outlives it."""
    async with AsyncAnthropic() as live:
        yield live


@pytest.mark.parametrize("model", sorted({CHEAP, DEEP}))
async def test_live_parse_accepts_the_schema_and_files(
    store: Store, client: AsyncAnthropic, model: str
) -> None:
    now = datetime.now(store.tz)
    budget = Budget(store, 1.0, clock=Clock(now))
    parser = ClaudeParser(client, model, budget=budget)
    system = build_system_prompt(store.projects(active_only=True), store.buckets(), store.areas())
    text = "renew the passport before the 20th, 30 min"
    result = await parser.parse(text, system, build_user_turn(text, ParseContext(now), "UTC"))
    assert result.parsed.intent == "dump"
    assert [t.title for t in result.parsed.tasks]
    assert 0 < budget.spent() < 0.1


def _live_bot(store: Store, client: AsyncAnthropic) -> tuple[Dispatcher, Budget]:
    now = datetime.now(store.tz)
    budget = Budget(store, 1.0, clock=Clock(now))
    voice = ClaudeVoice(client, {"cheap": CHEAP, "deep": DEEP}, budget)
    brain = Brain(store, voice, cap_usd=1.0)
    return Dispatcher(store, ClaudeParser(client, CHEAP, budget=budget), brain=brain), budget


async def test_live_talk_is_answered_and_never_filed(store: Store, client: AsyncAnthropic) -> None:
    """The Phase 1 failures: talk about tasks, a question, a correction."""
    bot, budget = _live_bot(store, client)
    for text in ["Dump a few tasks", "What it means?", "2+2?"]:
        [reply] = await bot.handle_text(text)
        assert reply.text and not reply.text.startswith("Filed")
    assert store.open_items() == []
    purposes = {r[0] for r in store.conn.execute("SELECT purpose FROM spend_ledger")}
    assert purposes == {"parse", "talk"}
    assert budget.spent() < 0.05


async def test_live_morning_is_voiced_and_a_low_day_is_coached(
    store: Store, client: AsyncAnthropic
) -> None:
    bot, budget = _live_bot(store, client)
    [filed] = await bot.handle_text("renew the passport before the 20th\ncall mom tonight")
    assert filed.text.startswith("Filed 2:")
    [morning] = await bot.handle_text("what's on my table")
    assert morning.html is not None and "<blockquote expandable>" in morning.html
    [coached] = await bot.handle_text("honestly I'm feeling low today, help me")
    assert coached.text and not coached.text.startswith("Filed")
    purposes = {r[0] for r in store.conn.execute("SELECT purpose FROM spend_ledger")}
    assert {"parse", "morning", "coach"} <= purposes
    assert budget.spent() < 0.2


async def test_live_a_note_is_kept_and_recalled(store: Store, client: AsyncAnthropic) -> None:
    """A thing to know is a note, a thing to do stays a task, and recall answers from notes."""
    bot, budget = _live_bot(store, client)
    [kept] = await bot.handle_text("remember that Raj is the broker for the Bhopal plot")
    assert kept.text.startswith("Noted"), kept.text
    [filed] = await bot.handle_text("remember to call mom tonight")
    assert filed.text.startswith("Filed"), filed.text
    assert [n.person or n.text for n in store.notes.recall("raj")]
    [answer] = await bot.handle_text("what do I know about Raj?")
    assert answer.html is not None and "Bhopal" in answer.html
    purposes = {r[0] for r in store.conn.execute("SELECT purpose FROM spend_ledger")}
    assert purposes == {"parse", "talk"}
    assert budget.spent() < 0.05
