"""Cost accounting with pre-flight estimates, reservations and hard checks.

Revision 3 (2026-12-23) — fixes confirmed by independent review:

1. record() ALWAYS persists the UsageRecord first; a limit breach discovered
   afterwards raises BUT the completed (paid) request stays in the accounting.
2. Missing usage is never recorded as 0 tokens / $0. Cost state is explicit:
   CONFIRMED / ESTIMATED / UNKNOWN (see types.CostState). UNKNOWN is never
   treated as free and blocks following paid calls under the default policy.
3. Unified pre-send control for sync/async generation AND auxiliary HTTP
   calls (list_models): calls, attempts, prompt/completion tokens and cost
   are all checked before anything is sent.
4. unknown_cost_policy="allow" no longer skips call/token limits: those
   checks run before the cost-unknown early return.
5. Combined budgets: a tracker can carry extra Budgets (run budget +
   connection budget + model budget). ALL of them apply simultaneously;
   passing an external tracker never cancels any budget.
6. Retry attempts are counted separately (max_attempts) and checked before
   each attempt.
7. Limits and prices are validated: negative, NaN and infinite values are
   rejected at configuration time and never bypass checks.
8. Honest limitation (unchanged): with concurrent or already in-flight
   requests a guaranteed hard monetary cap is impossible. Reservations
   narrow the overshoot window; the provider invoice remains the final
   billing authority. No guaranteed hard limit is claimed.
"""

from __future__ import annotations

import math
import threading
from dataclasses import dataclass, field
from typing import Optional, Sequence

from .types import (
    BudgetConfig,
    BudgetExceededError,
    CostState,
    UnknownCostError,
    UsageRecord,
    validate_nonnegative_finite,
)


def compute_cost_usd(
    prompt_tokens: int,
    completion_tokens: int,
    price_input_per_1m: Optional[float],
    price_output_per_1m: Optional[float],
) -> Optional[float]:
    """Cost in USD; None when either price is unknown or invalid.

    Invalid prices (negative/NaN/inf) are rejected loudly at configuration
    time via validate_nonnegative_finite; here they defensively yield None
    (unknown) rather than a bypass.
    """
    for price, name in ((price_input_per_1m, "input"), (price_output_per_1m, "output")):
        if price is None:
            return None
        if isinstance(price, bool) or not isinstance(price, (int, float)):
            return None
        if math.isnan(price) or math.isinf(price) or price < 0:
            return None
    return (prompt_tokens * price_input_per_1m + completion_tokens * price_output_per_1m) / 1_000_000


def estimate_tokens(messages: Sequence[dict], completion_estimate: int = 256) -> tuple[int, int]:
    """Rough token estimate (~4 chars/token) for pre-flight checks.

    APPROXIMATE by design: real tokenization happens provider-side. Used only
    for budget pre-checks and context-window checks, never for billing.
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
    """Thread-safe accumulator of usage, spend and cost reservations.

    `extra_budgets` are additional BudgetConfigs that apply SIMULTANEOUSLY
    with `budget` (e.g. run budget + connection budget + model budget).
    Every check iterates all of them; none can be cancelled by passing an
    external tracker.
    """

    budget: BudgetConfig = field(default_factory=BudgetConfig)
    extra_budgets: list[BudgetConfig] = field(default_factory=list)
    records: list[UsageRecord] = field(default_factory=list)
    # RLock (reentrant): checks hold the lock while reading totals that also
    # acquire it — a plain Lock would deadlock here. All counter updates
    # (records, reservations, attempts) happen under this one lock, so
    # parallel requests cannot race the counters.
    _lock: threading.RLock = field(default_factory=threading.RLock)
    _reserved_cost_usd: float = 0.0
    _attempts: int = 0

    # ------------------------------------------------------------------
    # Budget iteration
    # ------------------------------------------------------------------

    def _all_budgets(self) -> list[BudgetConfig]:
        return [self.budget, *self.extra_budgets]

    def add_budget(self, budget: BudgetConfig) -> None:
        """Attach an additional simultaneously-enforced budget."""
        with self._lock:
            self.extra_budgets.append(budget)

    # ------------------------------------------------------------------
    # Pre-flight (before sending anything)
    # ------------------------------------------------------------------

    def preflight(
        self,
        estimated_prompt_tokens: int,
        estimated_completion_tokens: int,
        price_input_per_1m: Optional[float],
        price_output_per_1m: Optional[float],
    ) -> Optional[float]:
        """Unified pre-send control. Returns the reserved cost estimate.

        Order matters: call/attempt/token limits are checked FIRST, so the
        unknown-cost early return can never bypass them. Cost is checked
        last. The estimate is reserved atomically under the lock.
        """
        if estimated_prompt_tokens < 0 or estimated_completion_tokens < 0:
            raise ValueError("token estimates must be >= 0")
        with self._lock:
            sent_count = sum(1 for r in self.records if r.sent)
            for b in self._all_budgets():
                if b.max_calls is not None and sent_count >= b.max_calls:
                    raise BudgetExceededError(
                        f"max_calls={b.max_calls} reached ({sent_count} sent calls recorded)"
                    )
                if b.max_attempts is not None and self._attempts >= b.max_attempts:
                    raise BudgetExceededError(
                        f"max_attempts={b.max_attempts} reached ({self._attempts} attempts)"
                    )
                if b.max_prompt_tokens is not None:
                    used = sum(r.prompt_tokens for r in self.records)
                    if used + estimated_prompt_tokens > b.max_prompt_tokens:
                        raise BudgetExceededError(
                            f"max_prompt_tokens={b.max_prompt_tokens} would be exceeded "
                            f"(used={used} + estimated={estimated_prompt_tokens})"
                        )
                if b.max_completion_tokens is not None:
                    used = sum(r.completion_tokens for r in self.records)
                    if used + estimated_completion_tokens > b.max_completion_tokens:
                        raise BudgetExceededError(
                            f"max_completion_tokens={b.max_completion_tokens} would be exceeded "
                            f"(used={used} + estimated={estimated_completion_tokens})"
                        )
            estimate = compute_cost_usd(
                estimated_prompt_tokens, estimated_completion_tokens,
                price_input_per_1m, price_output_per_1m,
            )
            if estimate is None:
                # Unknown cost: token/call limits above already applied.
                # Default policy blocks; "allow" proceeds but the call will
                # be recorded with cost_state=UNKNOWN (never as free).
                for b in self._all_budgets():
                    if b.unknown_cost_policy == "block":
                        raise UnknownCostError(
                            "Price for this model is unknown; per policy unknown-cost "
                            "calls are blocked (not treated as free). Set "
                            "unknown_cost_policy='allow' to opt in explicitly."
                        )
                return None
            for b in self._all_budgets():
                if (
                    b.max_estimated_cost_per_call_usd is not None
                    and estimate > b.max_estimated_cost_per_call_usd
                ):
                    raise BudgetExceededError(
                        f"Estimated call cost {estimate:.6f} USD exceeds per-call cap "
                        f"{b.max_estimated_cost_per_call_usd} USD"
                    )
                if b.max_cost_usd is not None:
                    spent = self._total_cost_locked()
                    if spent is None:
                        # Past UNKNOWN-cost calls make projection impossible.
                        if b.unknown_cost_policy == "block":
                            raise UnknownCostError(
                                "Past unknown-cost calls make cost projection impossible; "
                                "blocking per unknown_cost_policy='block'."
                            )
                    else:
                        projected = spent + self._reserved_cost_usd + estimate
                        if projected > b.max_cost_usd:
                            raise BudgetExceededError(
                                f"Projected spend {projected:.6f} USD (spent={spent:.6f} + "
                                f"reserved={self._reserved_cost_usd:.6f} + "
                                f"estimate={estimate:.6f}) exceeds max_cost_usd={b.max_cost_usd}"
                            )
            self._reserved_cost_usd += estimate
            return estimate

    def check_attempt(self) -> None:
        """Check attempt-level limits before EACH retry attempt.

        Called by the adapter before every HTTP attempt (including the
        first). Counts attempts separately from logical calls.
        """
        with self._lock:
            for b in self._all_budgets():
                if b.max_attempts is not None and self._attempts >= b.max_attempts:
                    raise BudgetExceededError(
                        f"max_attempts={b.max_attempts} reached ({self._attempts} attempts)"
                    )
            self._attempts += 1

    def release_reservation(self, estimate: Optional[float]) -> None:
        """Release a reservation exactly once (idempotent by amount)."""
        with self._lock:
            if estimate:
                self._reserved_cost_usd = max(0.0, self._reserved_cost_usd - estimate)

    # ------------------------------------------------------------------
    # Backward-compatible spent-based check (no estimation)
    # ------------------------------------------------------------------

    def check_before_call(self, estimated_prompt_tokens: int = 0) -> None:
        with self._lock:
            sent_count = sum(1 for r in self.records if r.sent)
            for b in self._all_budgets():
                if b.max_calls is not None and sent_count >= b.max_calls:
                    raise BudgetExceededError(
                        f"max_calls={b.max_calls} reached ({sent_count} sent calls recorded)"
                    )
                if b.max_cost_usd is not None:
                    spent = self._total_cost_locked()
                    if spent is not None and spent >= b.max_cost_usd:
                        raise BudgetExceededError(
                            f"max_cost_usd={b.max_cost_usd} reached (spent={spent:.4f})"
                        )

    # ------------------------------------------------------------------
    # Recording (after the call) — record FIRST, raise AFTER
    # ------------------------------------------------------------------

    def record(self, usage: UsageRecord, reservation: Optional[float] = None) -> None:
        """Persist the record unconditionally, then enforce limits.

        Revision 3 fix: a completed (possibly paid) request is ALWAYS saved.
        If a token limit is discovered to be breached afterwards, the
        BudgetExceededError is raised AFTER the record is stored, so the
        accounting never loses an executed request.
        """
        with self._lock:
            if reservation:
                self._reserved_cost_usd = max(0.0, self._reserved_cost_usd - reservation)
            self.records.append(usage)
            for b in self._all_budgets():
                if b.max_completion_tokens is not None:
                    used = sum(r.completion_tokens for r in self.records)
                    if used > b.max_completion_tokens:
                        raise BudgetExceededError(
                            f"max_completion_tokens={b.max_completion_tokens} exceeded "
                            f"(used={used}); the executed request is preserved in records"
                        )

    # ------------------------------------------------------------------
    # Totals with explicit cost states
    # ------------------------------------------------------------------

    def _total_cost_locked(self) -> Optional[float]:
        """Known-cost total over BILLABLE records; None if any billable record
        has UNKNOWN cost. Declared non-billable auxiliary records (e.g.
        GET /models) never poison the projection; their cost stays UNKNOWN
        in the ledger and the provider invoice remains the authority."""
        total = 0.0
        for r in self.records:
            if not r.billable:
                continue
            if r.cost_state is CostState.UNKNOWN or r.cost_usd is None:
                return None
            total += r.cost_usd
        return total

    @property
    def total_cost_usd(self) -> Optional[float]:
        """Total of known-cost records; None if any record is UNKNOWN."""
        with self._lock:
            return self._total_cost_locked()

    @property
    def confirmed_cost_usd(self) -> float:
        """Sum over CONFIRMED records only (unknown ones excluded, not zeroed)."""
        with self._lock:
            return sum(
                r.cost_usd or 0.0 for r in self.records
                if r.cost_state is CostState.CONFIRMED
            )

    @property
    def has_unknown_cost(self) -> bool:
        """True if any BILLABLE record has unknown cost."""
        with self._lock:
            return any(
                r.billable and (r.cost_state is CostState.UNKNOWN or r.cost_usd is None)
                for r in self.records
            )

    @property
    def auxiliary_call_count(self) -> int:
        with self._lock:
            return sum(1 for r in self.records if not r.billable)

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
            return max(self._attempts, sum(r.attempts for r in self.records))

    @property
    def call_count(self) -> int:
        with self._lock:
            return len(self.records)

    @property
    def sent_call_count(self) -> int:
        """Executed (sent) calls only; not-sent audit entries excluded."""
        with self._lock:
            return sum(1 for r in self.records if r.sent)

    def summary(self) -> dict:
        with self._lock:
            return {
                "calls": len(self.records),
                "http_attempts_incl_retries": self.total_attempts,
                "prompt_tokens": self.total_prompt_tokens,
                "completion_tokens": self.total_completion_tokens,
                "total_cost_usd": self._total_cost_locked(),
                "confirmed_cost_usd": self.confirmed_cost_usd,
                "has_unknown_cost": self.has_unknown_cost,
                "reserved_cost_usd": self._reserved_cost_usd,
                "auxiliary_calls": self.auxiliary_call_count,
                "cost_states": {
                    state.value: sum(1 for r in self.records if r.cost_state is state)
                    for state in CostState
                },
                "budgets": [
                    {
                        "max_cost_usd": b.max_cost_usd,
                        "max_calls": b.max_calls,
                        "max_attempts": b.max_attempts,
                        "unknown_cost_policy": b.unknown_cost_policy,
                    }
                    for b in self._all_budgets()
                ],
            }
