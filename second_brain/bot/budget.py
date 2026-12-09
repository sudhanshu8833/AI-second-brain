"""The monthly budget gate every Claude call passes through, and the spend it records.

`check` runs before a call with an upper-bound estimate and raises BudgetExhaustedError when the
call could take the month past its cap; the caller then answers without Claude. `record`
writes what a call actually cost. The month is the captain's local calendar month, so the
budget resets on the 1st.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import datetime
from typing import Any

from second_brain.core.budget import Tier, allowed, usage_cost
from second_brain.core.restdays import month_key
from second_brain.core.timeutil import local_date
from second_brain.store.repo import Store

log = logging.getLogger(__name__)


class BudgetExhaustedError(RuntimeError):
    """This call could take the month's Claude spend past its cap."""


class Budget:
    def __init__(
        self, store: Store, cap_usd: float, clock: Callable[[], datetime] | None = None
    ) -> None:
        self.store = store
        self.cap_usd = cap_usd
        self.clock = clock or (lambda: datetime.now(store.tz))

    def month(self, now: datetime | None = None) -> str:
        return month_key(local_date(now or self.clock(), self.store.tz))

    def spent(self, now: datetime | None = None) -> float:
        return self.store.month_spend(self.month(now))

    def check(self, model: str, estimate_usd: float, tier: Tier = "cheap") -> None:
        spent = self.spent()
        if not allowed(spent, estimate_usd, self.cap_usd, tier):
            log.warning(
                "budget: refused a %s call to %s (spent $%.4f, estimate $%.4f, cap $%.2f)",
                tier,
                model,
                spent,
                estimate_usd,
                self.cap_usd,
            )
            raise BudgetExhaustedError(f"spent ${spent:.2f} of ${self.cap_usd:.2f} this month")

    def record(self, model: str, purpose: str, usage: Mapping[str, Any]) -> float:
        now = self.clock()
        cost = usage_cost(model, usage)
        self.store.record_spend(
            model=model,
            purpose=purpose,
            month=self.month(now),
            cost_usd=cost.usd,
            now=now,
            input_tokens=cost.input_tokens,
            output_tokens=cost.output_tokens,
            cache_write_tokens=cost.cache_write_tokens,
            cache_read_tokens=cost.cache_read_tokens,
        )
        return cost.usd

    def record_estimate(self, model: str, purpose: str, estimate_usd: float) -> None:
        """A call whose usage is unknown (it failed after the model ran): book the estimate."""
        now = self.clock()
        self.store.record_spend(
            model=model,
            purpose=purpose,
            month=self.month(now),
            cost_usd=estimate_usd,
            now=now,
            estimated=True,
        )
