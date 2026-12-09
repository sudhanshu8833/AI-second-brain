"""ClaudeParser against a fake client: the budget gate, the ledger, and the wire conversion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import pytest

from second_brain.bot.budget import Budget, BudgetExhaustedError
from second_brain.bot.claude import ClaudeParser, ParseError
from second_brain.bot.dispatch import BUDGET_NOTE, Dispatcher
from second_brain.core.parse import WireMessage
from second_brain.store.repo import Store
from tests.conftest import Clock

USAGE = {"input_tokens": 40, "output_tokens": 200, "cache_read_input_tokens": 2900}


def wire(**overrides: Any) -> WireMessage:
    fields: dict[str, Any] = {
        "intent": "dump",
        "title": "Book dentist",
        "project_slug": "life-admin",
        "alternative_project_slugs": [],
        "bucket_slug": "",
        "bucket_kind": "",
        "energy": "admin",
        "estimate_min": 15,
        "priority": 0,
        "soft_deadline": "",
        "confidence": 0.9,
        "minutes_available": 0,
        "mood_energy": "",
        "project_filter": "",
        "area_filter": "",
        "item_refs": [],
        "edits": [],
        "defer_to": "",
        "assign_item_refs": [],
    }
    fields.update(overrides)
    return WireMessage(**fields)


@dataclass
class FakeUsage:
    data: dict[str, Any]

    def model_dump(self, **_: Any) -> dict[str, Any]:
        return dict(self.data)


@dataclass
class FakeResponse:
    parsed_output: WireMessage | None
    stop_reason: str = "end_turn"
    usage: FakeUsage = field(default_factory=lambda: FakeUsage(USAGE))


@dataclass
class FakeMessages:
    response: FakeResponse
    calls: list[dict[str, Any]] = field(default_factory=list)

    async def parse(self, **kwargs: Any) -> FakeResponse:
        self.calls.append(kwargs)
        return self.response


@dataclass
class FakeClient:
    messages: FakeMessages


def parser_for(response: FakeResponse, budget: Budget | None) -> tuple[ClaudeParser, FakeClient]:
    client = FakeClient(FakeMessages(response))
    return ClaudeParser(client, "claude-haiku-5-5", budget=budget), client  # type: ignore[arg-type]


async def test_parse_sends_the_wire_schema_and_books_the_cost(store: Store, clock: Clock) -> None:
    budget = Budget(store, 20.0, clock=clock)
    parser, client = parser_for(FakeResponse(wire()), budget)
    result = await parser.parse("book dentist", "system", "turn")
    assert result.parsed.project_slug == "life-admin" and result.parsed.priority is None
    [call] = client.messages.calls
    assert call["output_format"] is WireMessage
    assert call["model"] == "claude-haiku-5-5"
    row = store.conn.execute("SELECT model, purpose, cost_usd FROM spend_ledger").fetchone()
    assert (row["model"], row["purpose"]) == ("claude-haiku-5-5", "parse")
    assert row["cost_usd"] == pytest.approx((40 * 0.10 + 200 * 0.50 + 2900 * 0.01) / 1e6)


async def test_an_exhausted_budget_stops_the_call_before_it_is_made(
    store: Store, clock: Clock
) -> None:
    budget = Budget(store, 0.0, clock=clock)
    parser, client = parser_for(FakeResponse(wire()), budget)
    with pytest.raises(BudgetExhaustedError):
        await parser.parse("book dentist", "system", "turn")
    assert client.messages.calls == []


async def test_a_truncated_answer_is_still_paid_for(store: Store, clock: Clock) -> None:
    budget = Budget(store, 20.0, clock=clock)
    parser, _ = parser_for(FakeResponse(None, stop_reason="max_tokens"), budget)
    with pytest.raises(ParseError):
        await parser.parse("book dentist", "system", "turn")
    assert budget.spent() > 0


async def test_when_the_budget_is_spent_the_bot_still_files_without_claude(
    store: Store, clock: Clock
) -> None:
    budget = Budget(store, 0.0, clock=clock)
    parser, client = parser_for(FakeResponse(wire()), budget)
    bot = Dispatcher(store, parser, clock=clock)
    [reply] = await bot.handle_text("call the bank about the loan #life-admin ~15m")
    assert reply.text.startswith("Filed #1 in life-admin · light · 15m · P3")
    assert reply.text.endswith(BUDGET_NOTE)
    assert client.messages.calls == []
    item = store.get_item(1)
    assert item is not None and item.title == "call the bank about the loan"
    [done] = await bot.handle_text("done #1")
    assert done.text.startswith("#1 call the bank about the loan ✓")
    [plain] = await bot.handle_text("buy a new phone charger")
    assert plain.text.startswith("Filed #2 in inbox")
