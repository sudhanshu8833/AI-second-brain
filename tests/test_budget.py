"""The cost ledger and the monthly budget gate."""

from __future__ import annotations

import random
from datetime import date, datetime

import pytest

from second_brain.bot.budget import Budget, BudgetExhaustedError
from second_brain.core.budget import (
    DEEP_SHARE,
    FALLBACK_PRICE,
    allowed,
    estimate_cost,
    price_for,
    usage_cost,
)
from second_brain.core.restdays import month_key, roll_rest_days
from second_brain.store.repo import Store
from tests.conftest import IST, Clock

# A real usage block from a live claude-opus-5-5 parse call.
LIVE_USAGE = {
    "cache_creation": {"ephemeral_1h_input_tokens": 0, "ephemeral_5m_input_tokens": 2882},
    "cache_creation_input_tokens": 2882,
    "cache_read_input_tokens": 0,
    "input_tokens": 38,
    "output_tokens": 165,
}


def test_usage_cost_prices_every_token_kind() -> None:
    cost = usage_cost("claude-opus-5-5", LIVE_USAGE)
    # 38 x $4 + 2882 x 1.25 x $4 + 165 x $20, per million tokens.
    assert cost.usd == pytest.approx(0.017862)
    assert (cost.input_tokens, cost.output_tokens, cost.cache_write_tokens) == (38, 165, 2882)
    read = usage_cost("claude-haiku-5-5", {"cache_read_input_tokens": 1_000_000})
    assert read.usd == pytest.approx(0.01)


def test_an_unknown_model_is_charged_the_highest_price() -> None:
    assert price_for("claude-something-new") == FALLBACK_PRICE
    assert usage_cost("claude-something-new", {"output_tokens": 1000}).usd == pytest.approx(0.05)


def test_estimate_is_an_upper_bound() -> None:
    estimate = estimate_cost("claude-opus-5-5", 9000, 1024)
    actual = usage_cost("claude-opus-5-5", LIVE_USAGE).usd
    assert estimate > actual


def test_allowed_keeps_the_cap_and_a_reserve_from_deep_calls() -> None:
    assert allowed(19.0, 0.5, 20.0, "cheap")
    assert not allowed(19.8, 0.5, 20.0, "cheap")
    assert not allowed(20.0 * DEEP_SHARE - 0.1, 0.5, 20.0, "deep")
    assert allowed(1.0, 0.5, 20.0, "deep")


def test_budget_gate_refuses_past_the_cap_and_resets_next_month(store: Store) -> None:
    clock = Clock(datetime(2026, 12, 31, 23, 0, tzinfo=IST))
    budget = Budget(store, 0.02, clock=clock)
    budget.check("claude-opus-5-5", 0.01)
    assert budget.record("claude-opus-5-5", "parse", LIVE_USAGE) == pytest.approx(0.017862)
    with pytest.raises(BudgetExhaustedError):
        budget.check("claude-opus-5-5", 0.01)
    clock.advance(hours=2)  # 1 January, local time
    assert budget.month() == "2027-01"
    assert budget.spent() == 0.0
    budget.check("claude-opus-5-5", 0.01)


def test_budget_month_follows_the_captain_time_zone(store: Store) -> None:
    # 20:00 UTC on 31 Dec is already 1 Jan in India.
    budget = Budget(store, 20.0, clock=Clock(datetime.fromisoformat("2026-12-31T20:00:00+00:00")))
    assert budget.month() == "2027-01"


def test_rest_days_are_three_distinct_days_of_the_month() -> None:
    days = roll_rest_days(date(2027, 2, 1), random.Random(3))
    assert len(days) == 3 and len(set(days)) == 3 and days == sorted(days)
    assert all(d.year == 2027 and d.month == 2 for d in days)
    late = roll_rest_days(date(2027, 2, 20), random.Random(3))
    assert all(d >= date(2027, 2, 20) for d in late)
    last = roll_rest_days(date(2027, 2, 27), random.Random(3))
    assert last == [date(2027, 2, 27), date(2027, 2, 28)]
    assert month_key(date(2027, 2, 27)) == "2027-02"


def test_rest_day_rolls_vary_and_use_any_weekday() -> None:
    rolls = {tuple(roll_rest_days(date(2027, 3, 1), random.Random(seed))) for seed in range(50)}
    assert len(rolls) > 40
    weekdays = {d.weekday() for roll in rolls for d in roll}
    assert weekdays == set(range(7))
