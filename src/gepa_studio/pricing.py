"""Cost accounting with pre-flight estimates, reservations and hard checks.

Owner requirements (2026-12-23) implemented here:
- Predicted cost is checked BEFORE a request is sent (pre-flight).
- ALL calls are metered: generation, reflection, evaluation, retries
  (attempts counter), auxiliary calls (list_models etc.).
- Unknown price is NEVER treated as free: default policy blocks the call
  (UnknownCostError) unless explicitly allowed via unknown_cost_policy="allow".
- Honest limitation: with concurrent or already in-flight requests a
  guaranteed hard cap is impossible. Reservations narrow the overshoot
  window; they do not eliminate it. Do not claim a guaranteed hard limit.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Optional, Sequence

from .types import (
    BudgetConfig,
    BudgetExceededError,
    UnknownCostError,
    UsageRecord,
)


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


def estimate_tokens(messages: Sequence[dict], completion_estimate: int = 256) -> tuple[int, int]:
    """Rough token estimate (~4 chars/token) for pre-flight checks.

    Deliberately conservative-order-of-magnitude: real tokenization happens
    provider-side. Used only for budget pre-checks, never for billing.
    """
    chars = 0
    for m in messages:
        content = m.get("content", "")
        if isinstance(content, str):
            chars += len(content)
        else:
            chars += len(str(content))
        chars += len(m.get("role", "")) + 8  # message overhead
    prompt_est = max(chars // 4, 1)
    return prompt_est, completion_estimate


@dataclass
class CostTracker:
    """Thread-safe accumulator of usage, spend and cost reservations."""

    budget: BudgetConfig = field(default_factory=BudgetConfig)
    records: list[UsageRecord] = field(default_factory=list)
    # RLock (reentrant): preflight holds the lock while reading totals that
    # also acquire it — a plain Lock would deadlock here.
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _reserved_cost_usd: float = 0.0

    # ------------------------------------------------------------------
    # Pre-flight (before sending a request)
    # ------------------------------------------------------------------

    def preflight(
        self,
        estimated_prompt_tokens: int,
        estimated_completion_tokens: int,
        price_input_per_1m: Optional[float],
        price_output_per_1m: Optional[float],
    ) -> Optional[float]:
        """Check limits and reserve the estimated cost. Returns the estimate.

        Raises BudgetExceededError when a limit would be exceeded and
        UnknownCostError when the price is unknown and policy blocks it.
        The reservation is released by record(..., reservation=estimate)
        or release_reservation(estimate).
        """
        with self._lock:
            if self.budget.max_calls is not None and len(self.records) >= self.budget.max_calls:
                raise BudgetExceededError(
                    f"max_calls={self.budget.max_calls} reached "
                    f"({len(self.records)} calls recorded)"
                )
            estimate = compute_cost_usd(
                estimated_prompt_tokens, estimated_completion_tokens,
                price_input_per_1m, price_output_per_1m,
            )
            if estimate is None:
                if self.budget.unknown_cost_policy == "block":
                    raise UnknownCostError(
                        "Price for this model is unknown; per policy "
                        "unknown-cost calls are blocked (not treated as free). "
                        "Set unknown_cost_policy='allow' to opt in explicitly."
                    )
                # policy="allow": proceed, cost will be recorded as None
                return None
            if (
                self.budget.max_estimated_cost_per_call_usd is not None
                and estimate > self.budget.max_estimated_cost_per_call_usd
            ):
                raise BudgetExceededError(
                    f"Estimated call cost {estimate:.6f} USD exceeds per-call cap "
                    f"{self.budget.max_estimated_cost_per_call_usd} USD"
                )
            if self.budget.max_cost_usd is not None:
                spent = self._total_cost_locked()
                projected = (spent or 0.0) + self._reserved_cost_usd + estimate
                if spent is None:
                    # Some past call had unknown cost: cannot project safely.
                    if self.budget.unknown_cost_policy == "block":
                        raise UnknownCostError(
                            "Past unpriced calls make cost projection impossible; "
                            "blocking per unknown_cost_policy='block'."
                        )
                elif projected > self.budget.max_cost_usd:
                    raise BudgetExceededError(
                        f"Projected spend {projected:.6f} USD (spent={spent:.6f} + "
                        f"reserved={self._reserved_cost_usd:.6f} + estimate={estimate:.6f}) "
                        f"exceeds max_cost_usd={self.budget.max_cost_usd}"
                    )
            if self.budget.max_prompt_tokens is not None:
                used = sum(r.prompt_tokens for r in self.records)
                if used + estimated_prompt_tokens > self.budget.max_prompt_tokens:
                    raise BudgetExceededError(
                        f"max_prompt_tokens={self.budget.max_prompt_tokens} would be exceeded"
                    )
            self._reserved_cost_usd += estimate
            return estimate

    def release_reservation(self, estimate: Optional[float]) -> None:
        with self._lock:
            if estimate:
                self._reserved_cost_usd = max(0.0, self._reserved_cost_usd - estimate)

    # ------------------------------------------------------------------
    # Backward-compatible spent-based check (no estimation)
    # ------------------------------------------------------------------

    def check_before_call(self, estimated_prompt_tokens: int = 0) -> None:
        with self._lock:
            if self.budget.max_calls is not None and len(self.records) >= self.budget.max_calls:
                raise BudgetExceededError(
                    f"max_calls={self.budget.max_calls} reached "
                    f"({len(self.records)} calls recorded)"
                )
            if self.budget.max_cost_usd is not None:
                spent = self._total_cost_locked()
                if spent is not None and spent >= self.budget.max_cost_usd:
                    raise BudgetExceededError(
                        f"max_cost_usd={self.budget.max_cost_usd} reached (spent={spent:.4f})"
                    )

    # ------------------------------------------------------------------
    # Recording (after the call)
    # ------------------------------------------------------------------

    def record(self, usage: UsageRecord, reservation: Optional[float] = None) -> None:
        with self._lock:
            if reservation:
                self._reserved_cost_usd = max(0.0, self._reserved_cost_usd - reservation)
            if self.budget.max_completion_tokens is not None:
                used = sum(r.completion_tokens for r in self.records)
                if used + usage.completion_tokens > self.budget.max_completion_tokens:
                    raise BudgetExceededError(
                        f"max_completion_tokens={self.budget.max_completion_tokens} exceeded "
                        f"by record {usage.completion_tokens}"
                    )
            self.records.append(usage)

    # ------------------------------------------------------------------
    # Totals
    # ------------------------------------------------------------------

    def _total_cost_locked(self) -> Optional[float]:
        total = 0.0
        for r in self.records:
            if r.cost_usd is None:
                return None
            total += r.cost_usd
        return total

    @property
    def total_cost_usd(self) -> Optional[float]:
        """Total spend; None if any record has unknown cost."""
        with self._lock:
            return self._total_cost_locked()

    @property
    def reserved_cost_usd(self) -> float:
        with self._lock:
            return self._reserved_cost_usd

    @property
    def total_prompt_tokens(self) -> int:
        with self._lock:
            return sum(r.prompt_tokens for r in self.records)

    @property
    def total_completion_tokens(self) -> int:
        with self._lock:
            return sum(r.completion_tokens for r in self.records)

    @property
    def total_attempts(self) -> int:
        """All HTTP attempts including retries (retries may be billed)."""
        with self._lock:
            return sum(r.attempts for r in self.records)

    @property
    def call_count(self) -> int:
        with self._lock:
            return len(self.records)

    def summary(self) -> dict:
        return {
            "calls": self.call_count,
            "http_attempts_incl_retries": self.total_attempts,
            "prompt_tokens": self.total_prompt_tokens,
            "completion_tokens": self.total_completion_tokens,
            "total_cost_usd": self.total_cost_usd,
            "reserved_cost_usd": self.reserved_cost_usd,
            "budget": {
                "max_cost_usd": self.budget.max_cost_usd,
                "max_calls": self.budget.max_calls,
                "unknown_cost_policy": self.budget.unknown_cost_policy,
            },
        }
