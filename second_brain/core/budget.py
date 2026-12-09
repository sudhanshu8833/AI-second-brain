"""Claude spend: prices, the cost of a call, and the monthly budget rule. Pure functions.

The ledger (store) records what was spent; `bot.budget.Budget` applies `allowed` before every
Claude call. Claude never sees or decides any of this.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

Tier = Literal["cheap", "deep"]

# Deep calls may only use this share of the month's cap, so the cheap everyday voice always
# keeps the last part of the budget.
DEEP_SHARE = 0.8
# Characters per input token when estimating a call before it is made. Low on purpose: an
# estimate that is too high only makes the gate stricter.
CHARS_PER_TOKEN = 3.0
CACHE_WRITE_5M = 1.25
CACHE_WRITE_1H = 2.0


@dataclass(frozen=True)
class Price:
    """US dollars per million tokens."""

    input: float
    output: float
    cache_read: float


# First-party API prices (platform.claude.com pricing, December 2026).
PRICES: dict[str, Price] = {
    "claude-haiku-5-5": Price(input=0.10, output=0.50, cache_read=0.01),
    "claude-sonnet-5-5": Price(input=2.00, output=10.00, cache_read=0.20),
    "claude-opus-5-5": Price(input=4.00, output=20.00, cache_read=0.20),
    "claude-fable-5-1": Price(input=10.00, output=50.00, cache_read=0.25),
}
# A model id the table does not know is charged at the most expensive known price, so a
# misconfigured or new model can never slip past the cap.
FALLBACK_PRICE = max(PRICES.values(), key=lambda p: p.output)


def price_for(model: str) -> Price:
    return PRICES.get(model, FALLBACK_PRICE)


@dataclass(frozen=True)
class Cost:
    usd: float
    input_tokens: int
    output_tokens: int
    cache_write_tokens: int
    cache_read_tokens: int


def _int(usage: Mapping[str, Any], key: str) -> int:
    value = usage.get(key)
    return int(value) if isinstance(value, int | float) else 0


def usage_cost(model: str, usage: Mapping[str, Any]) -> Cost:
    """Dollar cost of one response's `usage` (thinking tokens are inside output_tokens)."""
    price = price_for(model)
    inp = _int(usage, "input_tokens")
    out = _int(usage, "output_tokens")
    read = _int(usage, "cache_read_input_tokens")
    write = _int(usage, "cache_creation_input_tokens")
    breakdown = usage.get("cache_creation")
    if isinstance(breakdown, Mapping):
        write_5m = _int(breakdown, "ephemeral_5m_input_tokens")
        write_1h = _int(breakdown, "ephemeral_1h_input_tokens")
        write_usd = (write_5m * CACHE_WRITE_5M + write_1h * CACHE_WRITE_1H) * price.input
        write = write_5m + write_1h
    else:
        write_usd = write * CACHE_WRITE_5M * price.input
    usd = (inp * price.input + out * price.output + read * price.cache_read + write_usd) / 1e6
    return Cost(usd, inp, out, write, read)


def estimate_cost(model: str, input_chars: int, max_output_tokens: int) -> float:
    """An upper-bound guess before the call: every input token uncached, full output used."""
    price = price_for(model)
    tokens_in = math.ceil(input_chars / CHARS_PER_TOKEN)
    return (tokens_in * price.input * CACHE_WRITE_5M + max_output_tokens * price.output) / 1e6


def allowed(spent_usd: float, estimate_usd: float, cap_usd: float, tier: Tier) -> bool:
    """May a call that could cost `estimate_usd` run, with `spent_usd` gone this month?"""
    limit = cap_usd * (DEEP_SHARE if tier == "deep" else 1.0)
    return spent_usd + estimate_usd <= limit
