"""ClaudeParser against a fake client: the budget gate, the ledger, and the wire conversion."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import anthropic
import httpx2
import pytest

from second_brain.bot.budget import Budget, BudgetExhaustedError
from second_brain.bot.claude import ClaudeParser, ClaudeVoice, ParseError, VoiceError
from second_brain.bot.dispatch import BUDGET_NOTE, Dispatcher
from second_brain.core.parse import WireMessage
from second_brain.core.voice import Utterance
from second_brain.store.repo import Store
from tests.conftest import Clock
from tests.wire import wire

USAGE = {"input_tokens": 40, "output_tokens": 200, "cache_read_input_tokens": 2900}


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
    raises: Exception | None = None

    async def parse(self, **kwargs: Any) -> FakeResponse:
        self.calls.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return self.response


def timed_out() -> anthropic.APITimeoutError:
    return anthropic.APITimeoutError(request=httpx2.Request("POST", "https://api.anthropic.com"))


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
    [task] = result.parsed.tasks
    assert task.project_slug == "life-admin" and task.priority is None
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


# -- the voice ---------------------------------------------------------------------------

VOICE_USAGE = {"input_tokens": 900, "output_tokens": 300, "cache_read_input_tokens": 2400}


@dataclass
class TextBlock:
    text: str
    type: str = "text"


@dataclass
class ThinkingBlock:
    thinking: str = "..."
    type: str = "thinking"


@dataclass
class FakeVoiceResponse:
    content: list[Any]
    model: str
    stop_reason: str = "end_turn"
    usage: FakeUsage = field(default_factory=lambda: FakeUsage(VOICE_USAGE))


@dataclass
class FakeBetaMessages:
    reply: str = "Morning. Two things today."
    stop_reason: str = "end_turn"
    served_by: str | None = None  # the model that answered, when a refusal fallback ran
    calls: list[dict[str, Any]] = field(default_factory=list)
    raises: Exception | None = None

    async def create(self, **kwargs: Any) -> FakeVoiceResponse:
        self.calls.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return FakeVoiceResponse(
            content=[ThinkingBlock(), TextBlock(self.reply)],
            model=self.served_by or kwargs["model"],
            stop_reason=self.stop_reason,
        )


@dataclass
class FakeBeta:
    messages: FakeBetaMessages


@dataclass
class FakeVoiceClient:
    beta: FakeBeta
    max_retries: int = 2

    def with_options(self, *, max_retries: int) -> FakeVoiceClient:
        self.max_retries = max_retries
        return self


MODELS = {"cheap": "claude-haiku-5-5", "deep": "claude-opus-5-5"}


def voice_for(budget: Budget | None, **kwargs: Any) -> tuple[ClaudeVoice, FakeBetaMessages]:
    messages = FakeBetaMessages(**kwargs)
    client = FakeVoiceClient(FakeBeta(messages))
    return ClaudeVoice(client, MODELS, budget), messages  # type: ignore[arg-type]


def utterance(tier: str = "cheap", purpose: str = "talk") -> Utterance:
    return Utterance(
        purpose=purpose,  # type: ignore[arg-type]
        tier=tier,  # type: ignore[arg-type]
        system="persona " * 400,
        brief="<context>...</context>",
        max_tokens=2000,
        effort="low",
    )


async def test_the_voice_caches_the_persona_and_books_the_cost(store: Store, clock: Clock) -> None:
    budget = Budget(store, 20.0, clock=clock)
    voice, messages = voice_for(budget, reply="**Morning.** Two things today.")
    speech = await voice.speak(utterance())
    assert speech.text == "Morning. Two things today."  # markdown stripped for Telegram
    [call] = messages.calls
    assert call["model"] == "claude-haiku-5-5"
    assert call["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert call["output_config"] == {"effort": "low"}
    assert call["fallbacks"] == "default" and call["betas"]
    row = store.conn.execute("SELECT model, purpose, cost_usd FROM spend_ledger").fetchone()
    assert (row["model"], row["purpose"]) == ("claude-haiku-5-5", "talk")
    assert row["cost_usd"] == pytest.approx((900 * 0.10 + 300 * 0.50 + 2400 * 0.01) / 1e6)


async def test_coaching_speaks_with_the_deep_model(store: Store, clock: Clock) -> None:
    voice, messages = voice_for(Budget(store, 20.0, clock=clock))
    await voice.speak(utterance("deep", "coach"))
    assert messages.calls[0]["model"] == "claude-opus-5-5"


async def test_deep_falls_back_to_cheap_when_the_deep_share_is_spent(
    store: Store, clock: Clock
) -> None:
    """Deep calls may use only 80% of the cap; past that the coach speaks with the cheap model."""
    budget = Budget(store, 1.0, clock=clock)
    store.record_spend(
        model="claude-opus-5-5",
        purpose="coach",
        month=budget.month(),
        cost_usd=0.79,
        now=clock(),
    )
    voice, messages = voice_for(budget)
    await voice.speak(utterance("deep", "coach"))
    assert messages.calls[0]["model"] == "claude-haiku-5-5"


async def test_an_exhausted_budget_stops_the_voice_before_it_calls(
    store: Store, clock: Clock
) -> None:
    voice, messages = voice_for(Budget(store, 0.0, clock=clock))
    with pytest.raises(BudgetExhaustedError):
        await voice.speak(utterance("deep", "coach"))
    assert messages.calls == []


async def test_a_refusal_fallback_is_priced_as_the_model_that_served_it(
    store: Store, clock: Clock
) -> None:
    budget = Budget(store, 20.0, clock=clock)
    voice, _ = voice_for(budget, served_by="claude-sonnet-5-5")
    speech = await voice.speak(utterance())
    assert speech.model == "claude-sonnet-5-5"
    row = store.conn.execute("SELECT model FROM spend_ledger").fetchone()
    assert row["model"] == "claude-sonnet-5-5"


@pytest.mark.parametrize(("reply", "stop_reason"), [("", "end_turn"), ("Morn", "max_tokens")])
async def test_an_unusable_answer_is_a_voice_error_and_still_paid_for(
    store: Store, clock: Clock, reply: str, stop_reason: str
) -> None:
    budget = Budget(store, 20.0, clock=clock)
    voice, _ = voice_for(budget, reply=reply, stop_reason=stop_reason)
    with pytest.raises(VoiceError):
        await voice.speak(utterance())
    assert budget.spent() > 0


async def test_a_parse_that_times_out_is_booked_at_its_estimate(store: Store, clock: Clock) -> None:
    budget = Budget(store, 20.0, clock=clock)
    client = FakeClient(FakeMessages(FakeResponse(None), raises=timed_out()))
    parser = ClaudeParser(client, "claude-haiku-5-5", budget=budget)  # type: ignore[arg-type]
    with pytest.raises(anthropic.APITimeoutError):
        await parser.parse("book dentist", "system", "turn")
    row = store.conn.execute("SELECT purpose, cost_usd FROM spend_ledger").fetchone()
    assert row["purpose"] == "parse" and row["cost_usd"] > 0


async def test_the_voice_retries_once_and_a_timeout_is_booked(store: Store, clock: Clock) -> None:
    budget = Budget(store, 20.0, clock=clock)
    voice, _ = voice_for(budget, raises=timed_out())
    assert voice.client.max_retries == 1  # a stuck voice holds up the next message
    with pytest.raises(anthropic.APITimeoutError):
        await voice.speak(utterance())
    row = store.conn.execute("SELECT purpose, cost_usd FROM spend_ledger").fetchone()
    assert row["purpose"] == "talk" and row["cost_usd"] > 0
