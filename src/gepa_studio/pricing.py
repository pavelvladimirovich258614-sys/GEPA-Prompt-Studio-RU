"""Cost accounting with pre-flight estimates, reservations and hard checks.

Revision 4 (2026-12-24) — fixes confirmed by independent review:

1. IN-FLIGHT RESERVATION OF CALL SLOTS: preflight() atomically reserves a
   logical-call slot (and the applicable token limits), so parallel requests
   cannot all pass a max_calls=1 check while their responses are pending.
   Completed AND in-flight requests are counted together.
2. SCOPED BUDGETS: a budget may be scoped to one connection
   (scope_connection_id) and/or one model (scope_model_id). Run budget
   counts the whole run; a connection budget counts only its connection;
   a model budget counts only that (connection, model) pair. All of them
   are enforced simultaneously; passing an external tracker never cancels
   any of them. Re-attaching a budget with the same scope REPLACES it
   (rebuilding a provider does not duplicate limits).
3. RESERVATIONS ARE IDENTITIES, NOT AMOUNTS: every preflight returns a
   unique Reservation; releasing it (or finalizing it via record()) happens
   exactly once. Releasing twice — or releasing after the record — never
   touches another request's reservation.
4. UNKNOWN-COST POLICY APPLIES WITHOUT A CAP: past billable UNKNOWN records
   (and in-flight unknown-cost reservations) make cost projection
   impossible; under unknown_cost_policy="block" following attempts and
   calls are refused EVEN IF no max_cost_usd is configured. Unknown is
   never free.
5. PER-ATTEMPT ACCOUNTING (enforced by the adapter using check_attempt):
   every sent HTTP attempt is recorded individually; a retry attempt is
   refused under the "block" policy once a previous attempt's billing is
   unknown. Logical calls (max_calls) and HTTP attempts (max_attempts)
   remain separate semantics.
6. Honest limitation (unchanged): with concurrent or already in-flight
   requests a guaranteed hard monetary cap is impossible. Reservations
   narrow the overshoot window; the provider invoice remains the final
   billing authority. No guaranteed hard limit is claimed.
"""

from __future__ import annotations

import math
import threading
import uuid
from dataclasses import dataclass, field
from typing import Optional, Sequence, Union

from .types import (
    BudgetConfig,
    BudgetExceededError,
    CostState,
    UnknownCostError,
    UsageRecord,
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
class Reservation:
    """A unique, individually releasable pre-flight reservation.

    One reservation == one in-flight LOGICAL call. It reserves a call slot,
    token headroom and (when the price is known) an estimated cost. The
    reservation is finalized by tracker.record() or released explicitly by
    tracker.release_reservation(); both are exactly-once operations keyed by
    the unique id — releasing twice or releasing a finalized reservation is
    a no-op and never touches other requests' reservations.
    """

    id: str
    connection_id: Optional[str]
    model_id: Optional[str]
    cost_usd: Optional[float]  # None = price unknown (policy already applied)
    prompt_tokens: int
    completion_tokens: int

    def scope_key(self) -> tuple[Optional[str], Optional[str]]:
        return (self.connection_id, self.model_id)


@dataclass
class CostTracker:
    """Thread-safe accumulator of usage, spend and in-flight reservations.

    `extra_budgets` are additional BudgetConfigs enforced SIMULTANEOUSLY
    with `budget` (run budget + connection budgets + model budgets). Every
    check iterates all of them with respect to their SCOPE: an unscoped
    budget counts everything the tracker sees; a scoped budget counts only
    records/reservations of its connection (and model). None of them can be
    cancelled by passing an external tracker.

    Concurrency: all counter updates and checks happen under one RLock, and
    preflight RESERVES the call slot + tokens + estimated cost atomically —
    so a second parallel preflight observes the first request as in-flight
    (this is what makes max_calls=1 hold under concurrency).
    """

    budget: BudgetConfig = field(default_factory=BudgetConfig)
    extra_budgets: list[BudgetConfig] = field(default_factory=list)
    records: list[UsageRecord] = field(default_factory=list)
    # RLock (reentrant): checks hold the lock while reading totals that also
    # acquire it — a plain Lock would deadlock here. All counter updates
    # (records, reservations, attempts) happen under this one lock, so
    # parallel requests cannot race the counters.
    _lock: threading.RLock = field(default_factory=threading.RLock)
    # Active (in-flight) reservations by unique id. Released/finalized
    # reservations are REMOVED, so the dict size == calls currently in flight.
    _reservations: dict[str, Reservation] = field(default_factory=dict)
    # HTTP attempts per (connection_id, model_id) scope key; retries included.
    _attempts: dict[tuple[Optional[str], Optional[str]], int] = field(default_factory=dict)

    # ------------------------------------------------------------------
    # Budget iteration / scoping
    # ------------------------------------------------------------------

    def _all_budgets(self) -> list[BudgetConfig]:
        return [self.budget, *self.extra_budgets]

    @staticmethod
    def _record_in_scope(b: BudgetConfig, r: UsageRecord) -> bool:
        if b.scope_connection_id is not None and r.connection_id != b.scope_connection_id:
            return False
        if b.scope_model_id is not None and r.model != b.scope_model_id:
            return False
        return True

    @staticmethod
    def _reservation_in_scope(b: BudgetConfig, res: Reservation) -> bool:
        if b.scope_connection_id is not None and res.connection_id != b.scope_connection_id:
            return False
        if b.scope_model_id is not None and res.model_id != b.scope_model_id:
            return False
        return True

    @staticmethod
    def _budget_applies_to_call(b: BudgetConfig, connection_id: Optional[str],
                                model_id: Optional[str]) -> bool:
        """Whether this budget governs the CURRENT call (scope match).

        A scoped budget's usage counts only its own scope, and its limits
        are enforced only on calls within that scope: connection A's
        max_calls=1 must never refuse connection B's call.
        """
        if b.scope_connection_id is not None and b.scope_connection_id != connection_id:
            return False
        if b.scope_model_id is not None and b.scope_model_id != model_id:
            return False
        return True

    def add_budget(self, budget: BudgetConfig) -> None:
        """Attach an additional simultaneously-enforced budget.

        Re-attaching a budget with the SAME scope (connection, model)
        REPLACES the previous one — rebuilding a provider for the same
        connection/model never duplicates its limits.
        """
        with self._lock:
            key = budget.scope_key()
            self.extra_budgets = [
                b for b in self.extra_budgets if b.scope_key() != key
            ]
            self.extra_budgets.append(budget)

    # ------------------------------------------------------------------
    # Scoped aggregation helpers (call with the lock held)
    # ------------------------------------------------------------------

    def _records_in_scope(self, b: BudgetConfig) -> list[UsageRecord]:
        return [r for r in self.records if self._record_in_scope(b, r)]

    def _reservations_in_scope(self, b: BudgetConfig) -> list[Reservation]:
        return [r for r in self._reservations.values() if self._reservation_in_scope(b, r)]

    def _sent_calls_in_scope(self, b: BudgetConfig) -> int:
        """Completed logical calls that were actually sent (scoped)."""
        ids: set[str] = set()
        ungrouped = 0
        for r in self._records_in_scope(b):
            if not r.sent:
                continue
            if r.logical_call_id is None:
                ungrouped += 1
            else:
                ids.add(r.logical_call_id)
        return len(ids) + ungrouped

    def _attempts_in_scope(self, b: BudgetConfig) -> int:
        total = 0
        for (cid, mid), n in self._attempts.items():
            if b.scope_connection_id is not None and cid != b.scope_connection_id:
                continue
            if b.scope_model_id is not None and mid != b.scope_model_id:
                continue
            total += n
        return total

    def _scope_has_unknown_locked(self, b: BudgetConfig) -> bool:
        """True if the scope contains a BILLABLE record with unknown cost
        (not-sent audit entries never poison the scope)."""
        for r in self._records_in_scope(b):
            if r.billable and (r.cost_state is CostState.UNKNOWN or r.cost_usd is None):
                return True
        return False

    def _scope_cost_locked(self, b: BudgetConfig) -> Optional[float]:
        """Known-cost total over BILLABLE in-scope records; None if any of
        them has unknown cost."""
        total = 0.0
        for r in self._records_in_scope(b):
            if not r.billable:
                continue
            if r.cost_state is CostState.UNKNOWN or r.cost_usd is None:
                return None
            total += r.cost_usd
        return total

    def _scope_reserved_cost_locked(self, b: BudgetConfig) -> Optional[float]:
        """Known-cost total of in-flight reservations in scope; None if any
        in-flight reservation has unknown cost (projection impossible)."""
        total = 0.0
        for res in self._reservations_in_scope(b):
            if res.cost_usd is None:
                return None
            total += res.cost_usd
        return total

    def _raise_if_past_unknown_blocks(self, b: BudgetConfig, *, estimate_known: bool) -> None:
        """unknown_cost_policy="block": refuse when projection is impossible —
        because of past billable UNKNOWN records, in-flight unknown-cost
        reservations, or an unknown price for THIS call. Applies regardless
        of whether any monetary cap is configured (revision 4)."""
        if b.unknown_cost_policy != "block":
            return
        if not estimate_known or self._scope_has_unknown_locked(b) \
                or self._scope_reserved_cost_locked(b) is None:
            raise UnknownCostError(
                "Cost projection is impossible (unknown price for this call, "
                "past calls with unknown cost, or in-flight unknown-cost "
                "reservations); unknown is not treated as free. Per "
                "unknown_cost_policy='block' the call/attempt is refused. "
                "Set unknown_cost_policy='allow' to opt in explicitly."
            )

    # ------------------------------------------------------------------
    # Pre-flight (before sending anything)
    # ------------------------------------------------------------------

    def preflight(
        self,
        estimated_prompt_tokens: int,
        estimated_completion_tokens: int,
        price_input_per_1m: Optional[float],
        price_output_per_1m: Optional[float],
        *,
        connection_id: Optional[str] = None,
        model_id: Optional[str] = None,
    ) -> Reservation:
        """Unified pre-send control. Returns the created Reservation.

        Order matters: call/attempt/token limits are checked FIRST (over
        completed records AND in-flight reservations), then the unknown-cost
        policy, then cost caps. The reservation (call slot + tokens +
        estimated cost) is created atomically under the lock.
        """
        if estimated_prompt_tokens < 0 or estimated_completion_tokens < 0:
            raise ValueError("token estimates must be >= 0")
        with self._lock:
            applicable = [
                b for b in self._all_budgets()
                if self._budget_applies_to_call(b, connection_id, model_id)
            ]
            for b in applicable:
                calls_used = self._sent_calls_in_scope(b) + len(self._reservations_in_scope(b))
                if b.max_calls is not None and calls_used >= b.max_calls:
                    raise BudgetExceededError(
                        f"max_calls={b.max_calls} reached "
                        f"({calls_used} sent or in-flight calls in this budget's scope)"
                    )
                if b.max_attempts is not None and self._attempts_in_scope(b) >= b.max_attempts:
                    raise BudgetExceededError(
                        f"max_attempts={b.max_attempts} reached "
                        f"({self._attempts_in_scope(b)} attempts in this budget's scope)"
                    )
                if b.max_prompt_tokens is not None:
                    used = (
                        sum(r.prompt_tokens for r in self._records_in_scope(b))
                        + sum(r.prompt_tokens for r in self._reservations_in_scope(b))
                    )
                    if used + estimated_prompt_tokens > b.max_prompt_tokens:
                        raise BudgetExceededError(
                            f"max_prompt_tokens={b.max_prompt_tokens} would be exceeded "
                            f"(used={used} + estimated={estimated_prompt_tokens})"
                        )
                if b.max_completion_tokens is not None:
                    used = (
                        sum(r.completion_tokens for r in self._records_in_scope(b))
                        + sum(r.completion_tokens for r in self._reservations_in_scope(b))
                    )
                    if used + estimated_completion_tokens > b.max_completion_tokens:
                        raise BudgetExceededError(
                            f"max_completion_tokens={b.max_completion_tokens} would be exceeded "
                            f"(used={used} + estimated={estimated_completion_tokens})"
                        )

            estimate = compute_cost_usd(
                estimated_prompt_tokens, estimated_completion_tokens,
                price_input_per_1m, price_output_per_1m,
            )
            # Unknown-cost policy: applies whether or not any monetary cap
            # is configured (revision 4). Covers past UNKNOWN records,
            # in-flight unknown reservations, and an unknown price for THIS
            # call.
            for b in applicable:
                self._raise_if_past_unknown_blocks(b, estimate_known=estimate is not None)

            if estimate is not None:
                for b in applicable:
                    if (
                        b.max_estimated_cost_per_call_usd is not None
                        and estimate > b.max_estimated_cost_per_call_usd
                    ):
                        raise BudgetExceededError(
                            f"Estimated call cost {estimate:.6f} USD exceeds per-call cap "
                            f"{b.max_estimated_cost_per_call_usd} USD"
                        )
                    if b.max_cost_usd is not None:
                        spent = self._scope_cost_locked(b)
                        if spent is not None:  # None -> policy check above refused (block)
                            reserved = self._scope_reserved_cost_locked(b) or 0.0
                            projected = spent + reserved + estimate
                            if projected > b.max_cost_usd:
                                raise BudgetExceededError(
                                    f"Projected spend {projected:.6f} USD "
                                    f"(spent={spent:.6f} + reserved={reserved:.6f} + "
                                    f"estimate={estimate:.6f}) exceeds max_cost_usd={b.max_cost_usd}"
                                )

            reservation = Reservation(
                id=uuid.uuid4().hex,
                connection_id=connection_id,
                model_id=model_id,
                cost_usd=estimate,
                prompt_tokens=estimated_prompt_tokens,
                completion_tokens=estimated_completion_tokens,
            )
            self._reservations[reservation.id] = reservation
            return reservation

    def check_attempt(
        self,
        *,
        connection_id: Optional[str] = None,
        model_id: Optional[str] = None,
    ) -> None:
        """Check attempt-level limits before EACH HTTP attempt (incl. first).

        Revision 4: besides max_attempts, the unknown-cost policy is
        re-checked before every attempt. If a previous attempt of this call
        was sent and failed (billing unknown), a retry under the "block"
        policy is refused: unknown billing is not free, and spending more on
        top of an unverifiable amount requires the explicit "allow" policy.
        Counts attempts separately from logical calls; the call slot
        reserved by preflight covers the whole logical call.
        """
        with self._lock:
            key = (connection_id, model_id)
            applicable = [
                b for b in self._all_budgets()
                if self._budget_applies_to_call(b, connection_id, model_id)
            ]
            for b in applicable:
                if b.max_attempts is not None and self._attempts_in_scope(b) >= b.max_attempts:
                    raise BudgetExceededError(
                        f"max_attempts={b.max_attempts} reached "
                        f"({self._attempts_in_scope(b)} attempts in this budget's scope)"
                    )
            for b in applicable:
                if b.unknown_cost_policy == "block" and self._scope_has_unknown_locked(b):
                    raise UnknownCostError(
                        "A previous attempt was sent but its billing is unknown; "
                        "per unknown_cost_policy='block' further attempts are refused. "
                        "Set unknown_cost_policy='allow' to opt in explicitly."
                    )
            self._attempts[key] = self._attempts.get(key, 0) + 1

    def release_reservation(self, reservation: Union[Reservation, str]) -> None:
        """Release a reservation exactly once (idempotent by unique id).

        Accepts the Reservation object or its string id. Releasing an
        already released/finalized (or unknown) id is a no-op — it can
        never consume another request's reservation. Amount-based release
        (a float) was removed in revision 4 and raises TypeError: an amount
        cannot identify WHICH reservation to release.
        """
        if not isinstance(reservation, (Reservation, str)):
            raise TypeError(
                "release_reservation() takes the Reservation object returned "
                "by tracker.preflight() (or its string id); amount-based "
                "release was removed in revision 4"
            )
        with self._lock:
            rid = reservation.id if isinstance(reservation, Reservation) else reservation
            self._reservations.pop(rid, None)

    # ------------------------------------------------------------------
    # Backward-compatible spent-based check (no estimation; legacy)
    # ------------------------------------------------------------------

    def check_before_call(self, estimated_prompt_tokens: int = 0) -> None:
        """LEGACY helper (completed records only; no in-flight reservation).

        Kept for backward compatibility; new code must use preflight(),
        which reserves the call slot and token headroom atomically.
        """
        with self._lock:
            sent_count = self._sent_calls_in_scope(self.budget)
            for b in self._all_budgets():
                if b.max_calls is not None and self._sent_calls_in_scope(b) >= b.max_calls:
                    raise BudgetExceededError(
                        f"max_calls={b.max_calls} reached ({sent_count} sent calls recorded)"
                    )
                if b.max_cost_usd is not None:
                    spent = self._scope_cost_locked(b)
                    if spent is not None and spent >= b.max_cost_usd:
                        raise BudgetExceededError(
                            f"max_cost_usd={b.max_cost_usd} reached (spent={spent:.4f})"
                        )

    # ------------------------------------------------------------------
    # Recording (after the call) — record FIRST, raise AFTER
    # ------------------------------------------------------------------

    def record(self, usage: UsageRecord, reservation: Optional[Reservation] = None) -> None:
        """Persist the record unconditionally, then enforce limits.

        The executed (possibly paid) request is ALWAYS saved. If a token
        limit is discovered to be breached afterwards, the
        BudgetExceededError is raised AFTER the record is stored. Passing
        the reservation finalizes it exactly once (idempotent).
        """
        if reservation is not None and not isinstance(reservation, Reservation):
            raise TypeError(
                "reservation must be a Reservation from tracker.preflight() "
                "(amount-based reservations were removed in revision 4)"
            )
        with self._lock:
            if reservation is not None:
                self._reservations.pop(reservation.id, None)
            self.records.append(usage)
            for b in self._all_budgets():
                if not self._record_in_scope(b, usage):
                    continue
                if b.max_completion_tokens is not None:
                    used = sum(r.completion_tokens for r in self._records_in_scope(b))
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
            return self._scope_has_unknown_locked(BudgetConfig())

    @property
    def auxiliary_call_count(self) -> int:
        with self._lock:
            return sum(1 for r in self.records if not r.billable)

    @property
    def reserved_cost_usd(self) -> float:
        """Sum of in-flight reservations' KNOWN estimated costs.

        In-flight reservations with unknown cost are not included here (they
        make the projection impossible — preflight refuses them under the
        default policy); see summary()."""
        with self._lock:
            total = 0.0
            for res in self._reservations.values():
                if res.cost_usd is not None:
                    total += res.cost_usd
            return total

    @property
    def in_flight_calls(self) -> int:
        """Logical calls currently reserved but not yet finalized/released."""
        with self._lock:
            return len(self._reservations)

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
            counter_total = sum(self._attempts.values())
            record_total = sum(r.attempts for r in self.records)
            return max(counter_total, record_total)

    @property
    def call_count(self) -> int:
        """Logical calls recorded (HTTP attempts of one call grouped by
        logical_call_id; ungrouped records count individually)."""
        with self._lock:
            return self._distinct_calls_locked(self.records)

    @property
    def sent_call_count(self) -> int:
        """Executed (sent) LOGICAL calls; not-sent audit entries excluded and
        retry attempts of one logical call counted once."""
        with self._lock:
            return self._distinct_calls_locked([r for r in self.records if r.sent])

    def _distinct_calls_locked(self, records: list[UsageRecord]) -> int:
        ids: set[str] = set()
        ungrouped = 0
        for r in records:
            if r.logical_call_id is None:
                ungrouped += 1
            else:
                ids.add(r.logical_call_id)
        return len(ids) + ungrouped

    def summary(self) -> dict:
        with self._lock:
            unknown_reservations = sum(
                1 for res in self._reservations.values() if res.cost_usd is None
            )
            return {
                "calls": len(self.records),
                "logical_calls": self.call_count,
                "http_attempts_incl_retries": self.total_attempts,
                "prompt_tokens": self.total_prompt_tokens,
                "completion_tokens": self.total_completion_tokens,
                "total_cost_usd": self._total_cost_locked(),
                "confirmed_cost_usd": self.confirmed_cost_usd,
                "has_unknown_cost": self.has_unknown_cost,
                "reserved_cost_usd": self.reserved_cost_usd,
                "in_flight_calls": len(self._reservations),
                "in_flight_unknown_cost_reservations": unknown_reservations,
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
                        "scope_connection_id": b.scope_connection_id,
                        "scope_model_id": b.scope_model_id,
                    }
                    for b in self._all_budgets()
                ],
            }
