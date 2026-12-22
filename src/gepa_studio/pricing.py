"""Cost accounting with hard budget enforcement.

Prices are optional: when a model's price is unknown, cost is recorded
as None and a warning is surfaced — we never invent prices.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Optional

from .types import BudgetConfig, BudgetExceededError, UsageRecord


@dataclass
class CostTracker:
    """Thread-safe accumulator of usage and spend."""

    budget: BudgetConfig = field(default_factory=BudgetConfig)
    records: list[UsageRecord] = field(default_factory=list)
    # RLock (reentrant): check_before_call holds the lock while reading
    # totals that also acquire it — a plain Lock would deadlock here.
    _lock: threading.RLock = field(default_factory=threading.RLock)

    def check_before_call(self, estimated_prompt_tokens: int = 0) -> None:
        """Raise BudgetExceededError if a new call would break a hard limit."""
        with self._lock:
            if self.budget.max_calls is not None and len(self.records) >= self.budget.max_calls:
                raise BudgetExceededError(
                    f"max_calls={self.budget.max_calls} reached "
                    f"({len(self.records)} calls recorded)"
                )
            if self.budget.max_cost_usd is not None:
                spent = self.total_cost_usd
                if spent is not None and spent >= self.budget.max_cost_usd:
                    raise BudgetExceededError(
                        f"max_cost_usd={self.budget.max_cost_usd} reached "
                        f"(spent={spent:.4f})"
                    )
            if self.budget.max_prompt_tokens is not None:
                used = sum(r.prompt_tokens for r in self.records)
                if used + estimated_prompt_tokens > self.budget.max_prompt_tokens:
                    raise BudgetExceededError(
                        f"max_prompt_tokens={self.budget.max_prompt_tokens} would be exceeded"
                    )

    def record(self, usage: UsageRecord) -> None:
        with self._lock:
            if self.budget.max_completion_tokens is not None:
                used = sum(r.completion_tokens for r in self.records)
                if used + usage.completion_tokens > self.budget.max_completion_tokens:
                    raise BudgetExceededError(
                        f"max_completion_tokens={self.budget.max_completion_tokens} exceeded "
                        f"by record {usage.completion_tokens}"
                    )
            self.records.append(usage)

    @property
    def total_cost_usd(self) -> Optional[float]:
        """Total spend; None if any record has unknown cost."""
        with self._lock:
            total = 0.0
            for r in self.records:
                if r.cost_usd is None:
                    return None
                total += r.cost_usd
            return total

    @property
    def total_prompt_tokens(self) -> int:
        with self._lock:
            return sum(r.prompt_tokens for r in self.records)

    @property
    def total_completion_tokens(self) -> int:
        with self._lock:
            return sum(r.completion_tokens for r in self.records)

    @property
    def call_count(self) -> int:
        with self._lock:
            return len(self.records)

    def summary(self) -> dict:
        return {
            "calls": self.call_count,
            "prompt_tokens": self.total_prompt_tokens,
            "completion_tokens": self.total_completion_tokens,
            "total_cost_usd": self.total_cost_usd,
            "budget": {
                "max_cost_usd": self.budget.max_cost_usd,
                "max_calls": self.budget.max_calls,
            },
        }


def compute_cost_usd(
    prompt_tokens: int,
    completion_tokens: int,
    price_input_per_1m: Optional[float],
    price_output_per_1m: Optional[float],
) -> Optional[float]:
    """Cost in USD; None when either price is unknown."""
    if price_input_per_1m is None or price_output_per_1m is None:
        return None
    return (prompt_tokens * price_input_per_1m + completion_tokens * price_output_per_1m) / 1_000_000
