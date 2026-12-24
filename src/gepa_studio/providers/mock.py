"""Mock provider for autonomous tests — never performs network calls.

Simulates:
- deterministic completions
- token usage metering
- rate limit / auth / server / timeout failures (via failure injection)
"""

from __future__ import annotations

import asyncio
from typing import Optional, Sequence

from ..errors import (
    AuthenticationError,
    ProviderError,
    RateLimitError,
    ServerError,
    TimeoutError as ProviderTimeoutError,
)
from ..types import BudgetConfig, ModelRole, ProviderConfig
from .base import BaseProvider, ChatMessage

# Failure kinds that can be injected for error-handling tests
FAILURE_KINDS = ("rate_limit", "auth", "server", "timeout")


class MockProvider(BaseProvider):
    """Deterministic provider double. No network, no API key required."""

    def __init__(
        self,
        config: Optional[ProviderConfig] = None,
        *,
        api_key: str = "mock-key",
        model: str = "mock-model",
        budget: Optional[BudgetConfig] = None,
        role: Optional[ModelRole] = None,
        tracker=None,
        response_text: str = "mock response",
        prompt_tokens: int = 10,
        completion_tokens: int = 5,
        fail_with: Optional[str] = None,
        fail_times: int = 10**9,
        models: Optional[list[str]] = None,
        connection_id: Optional[str] = None,
    ):
        cfg = config or ProviderConfig(
            name="mock",
            default_model=model,
            price_input_per_1m=1.0,
            price_output_per_1m=2.0,
        )
        super().__init__(
            cfg, api_key=api_key, model=model, budget=budget,
            tracker=tracker, role=role, connection_id=connection_id,
        )
        self.response_text = response_text
        self._prompt_tokens = prompt_tokens
        self._completion_tokens = completion_tokens
        self.fail_with = fail_with
        self.fail_times = fail_times
        self.calls: list[list[ChatMessage]] = []
        self._models = models or [model]

    def list_models(self) -> list[str]:
        """Mock model listing (no network). Unified pre-send control applies."""
        reservation = self.tracker.preflight(
            0, 0,
            self.config.price_input_per_1m, self.config.price_output_per_1m,
            connection_id=self.connection_id, model_id=self.model,
        )
        self._record_usage(
            model=self.model, prompt_tokens=0, completion_tokens=0,
            latency=0.001, success=True, reservation=reservation,
            usage_confirmed=False, billable=False,
        )
        return list(self._models)

    async def alist_models(self) -> list[str]:
        return self.list_models()

    def list_model_details(self) -> list[dict]:
        """Mock model details: ids only, context not reported."""
        return [
            {
                "model_id": model_id,
                "context_window": None,
                "context_source": None,
                "price_input_per_1m": None,
                "price_output_per_1m": None,
                "price_source": None,
                "price_declared_at": None,
                "capabilities": [],
                "metadata": {},
            }
            for model_id in self.list_models()
        ]

    async def alist_model_details(self) -> list[dict]:
        return self.list_model_details()

    def _maybe_fail(self) -> None:
        if self.fail_with and self.fail_times > 0:
            self.fail_times -= 1
            kind = self.fail_with
            if kind == "rate_limit":
                raise RateLimitError("mock 429", provider="mock", model=self.model)
            if kind == "auth":
                raise AuthenticationError("mock 401", provider="mock", model=self.model)
            if kind == "server":
                raise ServerError("mock 500", provider="mock", model=self.model)
            if kind == "timeout":
                raise ProviderTimeoutError("mock timeout", provider="mock", model=self.model)
            raise ProviderError(f"mock failure: {kind}", provider="mock", model=self.model)

    def _respond(self, messages: Sequence[ChatMessage]) -> str:
        self.calls.append(list(messages))
        self._maybe_fail()
        self._record_usage(
            model=self.model,
            prompt_tokens=self._prompt_tokens,
            completion_tokens=self._completion_tokens,
            latency=0.001,
            success=True,
        )
        return self.response_text

    def _preflight(self, messages: Sequence[ChatMessage]):
        from ..pricing import estimate_tokens
        prompt_est, completion_est = estimate_tokens(messages, self._completion_tokens)
        return self.tracker.preflight(
            prompt_est, completion_est,
            self.config.price_input_per_1m, self.config.price_output_per_1m,
            connection_id=self.connection_id, model_id=self.model,
        )

    async def achat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        **kwargs,
    ) -> str:
        reservation = self._preflight(messages)
        await asyncio.sleep(0)  # yield like a real async call
        try:
            result = self._respond(messages)
        except ProviderError as pe:
            self._record_usage(
                model=self.model, prompt_tokens=0, completion_tokens=0,
                latency=0.001, success=False, error_kind=type(pe).__name__,
                reservation=reservation, usage_confirmed=False,
            )
            raise
        except Exception:
            self.tracker.release_reservation(reservation)
            raise
        # release reservation against the actual record
        self.tracker.release_reservation(reservation)
        return result

    def chat(
        self,
        messages: Sequence[ChatMessage],
        *,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        **kwargs,
    ) -> str:
        reservation = self._preflight(messages)
        try:
            result = self._respond(messages)
        except ProviderError as pe:
            self._record_usage(
                model=self.model, prompt_tokens=0, completion_tokens=0,
                latency=0.001, success=False, error_kind=type(pe).__name__,
                reservation=reservation, usage_confirmed=False,
            )
            raise
        except Exception:
            self.tracker.release_reservation(reservation)
            raise
        self.tracker.release_reservation(reservation)
        return result
