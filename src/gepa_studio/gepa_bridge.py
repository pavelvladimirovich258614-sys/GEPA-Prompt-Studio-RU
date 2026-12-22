"""GEPA bridge: adapt Provider Manager callables to GEPA 0.1.4 protocols.

GEPA 0.1.4 accepts plain synchronous callables:
- LanguageModel (reflection_lm):  __call__(prompt: str | list[dict]) -> str
- ChatCompletionCallable (task_lm): __call__(messages: Sequence[ChatMessage]) -> str

This module wraps a BaseProvider into those callables, so GEPA runs real
optimization through OUR provider layer (with metering, budgets, retries)
without requiring litellm.
"""

from __future__ import annotations

from typing import Any, Optional, Sequence, Union

from .providers.base import BaseProvider, ChatMessage
from .types import ModelRole


class GepaReflectionLM:
    """Satisfies gepa.proposer.reflective_mutation.base.LanguageModel.

    GEPA passes either a plain string prompt or a list of chat messages.
    """

    def __init__(self, provider: BaseProvider, *, model: Optional[str] = None,
                 max_tokens: Optional[int] = None, temperature: Optional[float] = None):
        self.provider = provider
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature

    def __call__(self, prompt: Union[str, list[dict[str, Any]]]) -> str:
        if isinstance(prompt, str):
            messages: list[ChatMessage] = [{"role": "user", "content": prompt}]
        else:
            messages = [dict(m) for m in prompt]
        return self.provider.chat(
            messages,
            model=self.model,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
        )


class GepaTaskLM:
    """Satisfies gepa.adapters.default_adapter.ChatCompletionCallable."""

    def __init__(self, provider: BaseProvider, *, model: Optional[str] = None,
                 max_tokens: Optional[int] = None, temperature: Optional[float] = None):
        self.provider = provider
        self.model = model
        self.max_tokens = max_tokens
        self.temperature = temperature

    def __call__(self, messages: Sequence[ChatMessage]) -> str:
        return self.provider.chat(
            list(messages),
            model=self.model,
            max_tokens=self.max_tokens,
            temperature=self.temperature,
        )


def as_reflection_lm(provider: BaseProvider, **kw) -> GepaReflectionLM:
    return GepaReflectionLM(provider, **kw)


def as_task_lm(provider: BaseProvider, **kw) -> GepaTaskLM:
    return GepaTaskLM(provider, **kw)
