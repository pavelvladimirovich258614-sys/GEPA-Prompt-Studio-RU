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
    BudgetConfig,
    CapabilitySet,
    Modality,
    ModelRole,
    ProviderConfig,
    ProviderStatus,
    UsageRecord,
)

ChatMessage = dict  # {"role": str, "content": str | list}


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
    ):
        self.config = config
        self.api_key = api_key
        self.model = model or config.default_model or ""
        self.budget = budget or BudgetConfig()
        self.tracker = tracker or CostTracker(budget=self.budget)
        self.role = role
        self._verified: set[Modality] = set()

    # ------------------------------------------------------------------
    # Status and capabilities
    # ------------------------------------------------------------------

    @property
    def status(self) -> ProviderStatus:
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
        reservation: Optional[float] = None,
    ) -> UsageRecord:
        cost = compute_cost_usd(
            prompt_tokens,
            completion_tokens,
            self.config.price_input_per_1m,
            self.config.price_output_per_1m,
        )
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
        )
        self.tracker.record(record, reservation=reservation)
        return record

    def _now(self) -> float:
        return time.perf_counter()
