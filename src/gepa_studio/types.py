"""Shared types for the Provider Manager.

Honesty rules encoded in types:
- ProviderStatus never claims TESTED without a real live check.
- Capabilities are declared per provider and can be overridden via env,
  but unknown capabilities are UNVERIFIED, never assumed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class ModelRole(str, Enum):
    """Independent model roles. Each role is assigned separately."""

    TASK = "task_model"
    REFLECTION = "reflection_model"
    EVALUATOR = "evaluator_model"
    VISION = "vision_model"
    AUDIO = "audio_model"
    PROMPT_GENERATOR = "prompt_generator_model"


class Modality(str, Enum):
    """Input/output modalities a provider may support."""

    TEXT = "text"
    IMAGE_INPUT = "image_input"
    VIDEO_INPUT = "video_input"
    AUDIO_INPUT = "audio_input"
    STRUCTURED_OUTPUT = "structured_output"
    STREAMING = "streaming"
    TOOL_CALLING = "tool_calling"
    IMAGE_GENERATION = "image_generation"
    VIDEO_GENERATION = "video_generation"


class ProviderStatus(str, Enum):
    """Lifecycle status of a provider configuration.

    NOT CONFIGURED -> no API key present.
    CONFIGURED     -> key present, but no live call has verified it.
    TESTED         -> a real live call succeeded (set only by a live check,
                      never by configuration alone).
    """

    NOT_CONFIGURED = "NOT CONFIGURED"
    CONFIGURED = "CONFIGURED"
    TESTED = "TESTED"


@dataclass(frozen=True)
class CapabilitySet:
    """Declared capabilities of one provider/model combination.

    `verified` marks capabilities confirmed by a real live call.
    Unverified capabilities are declarations, not guarantees.
    """

    declared: frozenset[Modality] = frozenset()
    verified: frozenset[Modality] = frozenset()

    def supports(self, modality: Modality, *, require_verified: bool = False) -> bool:
        if require_verified:
            return modality in self.verified
        return modality in self.declared

    def with_declared(self, *modalities: Modality) -> "CapabilitySet":
        return CapabilitySet(
            declared=self.declared | frozenset(modalities),
            verified=self.verified,
        )

    def with_verified(self, *modalities: Modality) -> "CapabilitySet":
        return CapabilitySet(
            declared=self.declared | frozenset(modalities),
            verified=self.verified | frozenset(modalities),
        )


@dataclass(frozen=True)
class ProviderConfig:
    """Static configuration of one provider (from env or code)."""

    name: str
    base_url: Optional[str] = None
    default_model: Optional[str] = None
    api_key_env: str = ""
    # Declared capabilities for the default model; empty = unknown.
    capabilities: CapabilitySet = field(default_factory=CapabilitySet)
    # Pricing per 1M tokens, USD. None = unknown price.
    price_input_per_1m: Optional[float] = None
    price_output_per_1m: Optional[float] = None
    docs_url: Optional[str] = None
    notes: str = ""


@dataclass(frozen=True)
class RoleAssignment:
    """Binding of a role to a concrete provider + model."""

    role: ModelRole
    provider: str
    model: str


@dataclass
class UsageRecord:
    """One metered API call."""

    provider: str
    model: str
    role: Optional[ModelRole]
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Optional[float]  # None when price is unknown
    latency_seconds: float
    success: bool
    error_kind: Optional[str] = None


@dataclass
class BudgetConfig:
    """Spend limits for a run. All None = no limit (not recommended)."""

    max_cost_usd: Optional[float] = None
    max_calls: Optional[int] = None
    max_prompt_tokens: Optional[int] = None
    max_completion_tokens: Optional[int] = None
    timeout_seconds: float = 60.0
    max_retries: int = 3


class BudgetExceededError(RuntimeError):
    """Raised when a configured budget limit would be exceeded."""
