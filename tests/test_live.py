"""Opt-in live smoke: the real parse schema against the real API (costs a fraction of a cent).

The fixture tests replay recorded parses and never send the schema, which is how a schema the
API rejects ("Schema is too complex") once shipped. Run before changing the parse contract:

    set -a; source ./.env; set +a; SB_LIVE_SMOKE=1 .venv/bin/pytest tests/test_live.py
"""

from __future__ import annotations

import os
from datetime import datetime

import pytest
from anthropic import AsyncAnthropic

from second_brain.bot.budget import Budget
from second_brain.bot.claude import ClaudeParser
from second_brain.config import DEFAULT_MODEL_CHEAP, DEFAULT_MODEL_DEEP
from second_brain.core.parse import ParseContext, build_system_prompt, build_user_turn
from second_brain.store.repo import Store
from tests.conftest import Clock

pytestmark = pytest.mark.skipif(
    os.environ.get("SB_LIVE_SMOKE") != "1" or not os.environ.get("ANTHROPIC_API_KEY"),
    reason="live smoke runs only with SB_LIVE_SMOKE=1 and ANTHROPIC_API_KEY",
)


@pytest.mark.parametrize(
    "model",
    sorted(
        {
            os.environ.get("SB_MODEL_CHEAP") or DEFAULT_MODEL_CHEAP,
            os.environ.get("SB_MODEL_DEEP") or DEFAULT_MODEL_DEEP,
        }
    ),
)
async def test_live_parse_accepts_the_schema_and_files(store: Store, model: str) -> None:
    now = datetime.now(store.tz)
    budget = Budget(store, 1.0, clock=Clock(now))
    parser = ClaudeParser(AsyncAnthropic(), model, budget=budget)
    system = build_system_prompt(store.projects(active_only=True), store.buckets(), store.areas())
    text = "renew the passport before the 20th, 30 min"
    result = await parser.parse(text, system, build_user_turn(text, ParseContext(now), "UTC"))
    assert result.parsed.intent == "dump"
    assert result.parsed.title
    assert 0 < budget.spent() < 0.1
