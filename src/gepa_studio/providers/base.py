"""Abstract provider interface.

Every concrete provider implements:
- async chat completion (primary interface)
- sync chat completion (for GEPA callables, which are synchronous)
- capability declaration and status reporting
"""

from __future__ import annotations

import time
from abc import ABC, abstractmethod
from typing import Optional, Sequence

from ..errors import ModalityNotSupportedError
from ..pricing import CostTracker, compute_cost_usd
from ..types import (
    AuthType,
    BudgetConfig,
    CapabilitySet,
    CostState,
    Modality,
    ModelRole,
    ProviderConfig,
    ProviderStatus,
    UsageRecord,
)

ChatMessage = dict  # {"role": str, "content": str | list}


def normalize_usage(usage) -> tuple[int, int, bool]:
    """Normalize provider usage into (prompt_tokens, completion_tokens, confirmed).

    Revision 4.1: usage is CONFIRMED only when BOTH counters are present and
    valid non-negative integers — an explicit 0/0 IS a confirmed zero. A
    missing, None, negative, boolean or non-integer counter makes the usage
    UNCONFIRMED: the record gets 0/0 placeholders with cost UNKNOWN (never a
    confirmed zero, never None in numeric aggregates). Partial usage (one
    counter present, the other not) is unconfirmed as a whole: a partly
    known token count must not imply a confirmed zero for the other part.
    """
    if usage is None:
        return 0, 0, False

    def _valid(v) -> bool:
        return isinstance(v, int) and not isinstance(v, bool) and v >= 0

    prompt = getattr(usage, "prompt_tokens", None)
    completion = getattr(usage, "completion_tokens", None)
    if _valid(prompt) and _valid(completion):
        return prompt, completion, True
    return 0, 0, False


class BaseProvider(ABC):
    """Base class for all cloud model providers."""

    def __init__(
        self,
        config: ProviderConfig,
        *,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
        budget: Optional[BudgetConfig] = None,
        tracker: Optional[CostTracker] = None,
        role: Optional[ModelRole] = None,
        connection_id: Optional[str] = None,
    ):
        self.config = config
        self.api_key = api_key
        self.model = model or config.default_model or ""
        self.budget = budget or BudgetConfig()
        self.tracker = tracker or CostTracker(budget=self.budget)
        self.role = role
        # Owning connection id (set by the factory for saved connections).
        # Records carry it so scoped budgets (connection/model) can count
        # only their own usage.
        self.connection_id = connection_id
        self._verified: set[Modality] = set()

    # ------------------------------------------------------------------
    # Status and capabilities
    # ------------------------------------------------------------------

    @property
    def status(self) -> ProviderStatus:
        if self.config.auth_style == AuthType.NONE.value:
            # No credential required by design; still not TESTED until a
            # real call succeeds.
            return ProviderStatus.TESTED if self._verified else ProviderStatus.CONFIGURED
        if not self.api_key:
            return ProviderStatus.NOT_CONFIGURED
        if self._verified:
            return ProviderStatus.TESTED
        return ProviderStatus.CONFIGURED

    @property
    def capabilities(self) -> CapabilitySet:
        return CapabilitySet(
            declared=self.config.capabilities.declared,
            verified=self.config.capabilities.verified | frozenset(self._verified),
        )

    def require_modality(self, modality: Modality) -> None:
        """Raise if the modality is not declared for this provider."""
        if not self.capabilities.supports(modality):
            raise ModalityNotSupportedError(
                f"Provider '{self.config.name}' model '{self.model}' does not declare "
                f"modality '{modality.value}'. Declared: "
                f"{sorted(m.value for m in self.capabilities.declared) or 'none'}",
                provider=self.config.name,
                model=self.model,
            )

    def mark_verified(self, *modalities: Modality) -> None:
        """Mark modalities as verified by a real live call."""
        self._verified.update(modalities)

    def require_configured(self) -> None:
        if self.config.auth_style == AuthType.NONE.value:
            return  # no authorization required by design
        if self.status is ProviderStatus.NOT_CONFIGURED:
            from ..errors import AuthenticationError
            raise AuthenticationError(
                f"Provider '{self.config.name}' is NOT CONFIGURED: "
                f"environment variable {self.config.api_key_env} is not set.",
                provider=self.config.name,
                model=self.model,
            )

    # ------------------------------------------------------------------
    # Completion interface
    # ------------------------------------------------------------------

    @abstractmethod
    async def achat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        **kwargs,
    ) -> str:
        """Async chat completion. Returns assistant text."""

    @abstractmethod
    def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        **kwargs,
    ) -> str:
        """Sync chat completion (used by GEPA callables)."""

    # ------------------------------------------------------------------
    # Metering helpers
    # ------------------------------------------------------------------

    def _record_usage(
        self,
        *,
        model: str,
        prompt_tokens: int,
        completion_tokens: int,
        latency: float,
        success: bool,
        error_kind: Optional[str] = None,
        attempts: int = 1,
        reservation=None,
        usage_confirmed: bool = True,
        sent: bool = True,
        cost_state: Optional[CostState] = None,
        billable: bool = True,
        logical_call_id: Optional[str] = None,
    ) -> UsageRecord:
        """Record one metered record (one HTTP attempt since revision 4).

        Revision 3: a successful response WITHOUT provider usage is never
        recorded as 0 tokens / $0. When usage is not confirmed, cost_state
        is UNKNOWN and cost_usd is None (unknown, not free) — even when
        prices are known, because the token counts themselves are unknown.
        Revision 4: records carry connection_id and logical_call_id so
        scoped budgets can count only their own usage and max_calls counts
        logical calls, not HTTP attempts.
        """
        if cost_state is None:
            if not sent:
                cost_state = CostState.UNKNOWN
            elif not usage_confirmed:
                cost_state = CostState.UNKNOWN
            else:
                cost = compute_cost_usd(
                    prompt_tokens,
                    completion_tokens,
                    self.config.price_input_per_1m,
                    self.config.price_output_per_1m,
                )
                cost_state = CostState.CONFIRMED if cost is not None else CostState.UNKNOWN
        if cost_state is CostState.UNKNOWN:
            cost = None
        else:
            cost = compute_cost_usd(
                prompt_tokens,
                completion_tokens,
                self.config.price_input_per_1m,
                self.config.price_output_per_1m,
            )
            if cost is None:
                cost_state = CostState.UNKNOWN
        record = UsageRecord(
            provider=self.config.name,
            model=model,
            role=self.role,
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            cost_usd=cost,
            latency_seconds=latency,
            success=success,
            error_kind=error_kind,
            attempts=attempts,
            cost_state=cost_state,
            sent=sent,
            billable=billable,
            connection_id=self.connection_id,
            logical_call_id=logical_call_id,
        )
        self.tracker.record(record, reservation=reservation)
        return record

    def _record_not_sent(self, *, model: str, latency: float, error_kind: str,
                         reservation=None, logical_call_id: Optional[str] = None) -> UsageRecord:
        """Audit entry for a request that never left the process.

        Kept separate from executed calls: sent=False, cost UNKNOWN, and it
        does not count as a billed call. The reservation is released.
        """
        record = UsageRecord(
            provider=self.config.name,
            model=model,
            role=self.role,
            prompt_tokens=0,
            completion_tokens=0,
            cost_usd=None,
            latency_seconds=latency,
            success=False,
            error_kind=error_kind,
            attempts=0,
            cost_state=CostState.UNKNOWN,
            sent=False,
            billable=False,  # nothing was sent; never billable
            connection_id=self.connection_id,
            logical_call_id=logical_call_id,
        )
        self.tracker.record(record, reservation=reservation)
        return record

    def _now(self) -> float:
        return time.perf_counter()
