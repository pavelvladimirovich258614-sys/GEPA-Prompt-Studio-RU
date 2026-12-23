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


class AuthType(str, Enum):
    """Authorization schemes for provider connections."""

    BEARER = "bearer"            # Authorization: Bearer <key> (OpenAI SDK default)
    X_API_KEY = "x_api_key"      # x-api-key: <key> (Anthropic-compatible)
    CUSTOM_HEADER = "custom_header"  # arbitrary header name, set via extra_headers
    NONE = "none"                # no auth (local/open gateways)


class CostState(str, Enum):
    """How the cost of a recorded call is known.

    CONFIRMED  — provider returned usage AND a price exists for this exact
                 model; cost computed from real tokens. Still not a billing
                 guarantee (provider invoice is the final authority).
    ESTIMATED  — cost is a pre-flight estimate, not a measured value.
    UNKNOWN    — usage missing, price missing, or request outcome unknown.
                 Never treated as free.
    """

    CONFIRMED = "confirmed"
    ESTIMATED = "estimated"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ModelPrice:
    """Declared price for ONE specific model, with provenance.

    source/date describe where the declaration came from. A declared price is
    NOT verified billing: a live generation confirms token counts (usage),
    never the price itself.
    """

    input_per_1m: float
    output_per_1m: float
    source: str          # e.g. "https://docs.mistral.ai/inference/pricing"
    declared_at: str     # ISO date of the declaration check
    notes: str = ""


def validate_nonnegative_finite(value, name: str, *, allow_none: bool = True) -> None:
    """Reject negative, NaN and infinite limit/price values.

    These must never bypass budget checks.
    """
    if value is None:
        if allow_none:
            return
        raise ValueError(f"{name} must not be None")
    import math
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a number, got {type(value).__name__}")
    if math.isnan(value) or math.isinf(value):
        raise ValueError(f"{name} must be finite, got {value}")
    if value < 0:
        raise ValueError(f"{name} must be >= 0, got {value}")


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
    auth_style: str = "bearer"
    default_headers: dict = field(default_factory=dict)
    auth_header_name: Optional[str] = None
    context_window: Optional[int] = None
    # Price provenance (declared, NOT verified billing)
    price_source: Optional[str] = None
    price_declared_at: Optional[str] = None


@dataclass(frozen=True)
class RoleAssignment:
    """Binding of a role to a concrete provider + model."""

    role: ModelRole
    provider: str
    model: str


@dataclass
class UsageRecord:
    """One metered record.

    Since revision 4 a record represents ONE HTTP attempt (retry attempts
    are recorded individually — success of the last attempt does not erase
    the billing uncertainty of earlier sent attempts). Logical calls are
    grouped by `logical_call_id`; limit semantics (max_calls) count logical
    calls, not HTTP attempts.
    """

    provider: str
    model: str
    role: Optional[ModelRole]
    prompt_tokens: int
    completion_tokens: int
    cost_usd: Optional[float]  # None when price is unknown
    latency_seconds: float
    success: bool
    error_kind: Optional[str] = None
    attempts: int = 1  # HTTP attempts represented by this record (1 = one attempt)
    cost_state: CostState = CostState.UNKNOWN  # default: never assume confirmed
    sent: bool = True  # False = request never left the process (pre-send failure)
    billable: bool = True  # False = declared non-billable auxiliary (e.g. GET /models);
                           # declared, not verified — provider invoice prevails
    connection_id: Optional[str] = None  # owning connection (for scoped budgets)
    logical_call_id: Optional[str] = None  # groups HTTP attempts of one logical call


@dataclass
class BudgetConfig:
    """Spend limits for a run. All None = no limit (not recommended).

    Honesty notes (owner requirements 2026-12-23):
    - unknown_cost_policy="block" (default): a call whose price is unknown is
      NOT treated as free — it is blocked unless explicitly allowed.
    - Cost checks happen BEFORE sending (pre-flight estimate) and AFTER
      (actual usage). With concurrent/in-flight requests a hard guarantee is
      impossible; reservations narrow the overshoot window but do not
      eliminate it. Do not claim a guaranteed hard cap.
    """

    max_cost_usd: Optional[float] = None
    max_calls: Optional[int] = None
    max_prompt_tokens: Optional[int] = None
    max_completion_tokens: Optional[int] = None
    timeout_seconds: float = 60.0
    max_retries: int = 3
    unknown_cost_policy: str = "block"  # "block" | "allow"
    # Maximum estimated cost of a single call; None = no per-call cap.
    max_estimated_cost_per_call_usd: Optional[float] = None
    # Optional cap on HTTP attempts (retries included), counted separately
    # from logical calls.
    max_attempts: Optional[int] = None
    # Budget SCOPE (revision 4). Both None = run scope (counts everything the
    # tracker sees). scope_connection_id restricts counting to records of one
    # connection; scope_model_id further restricts to one model of that
    # connection. Scoped budgets are enforced SIMULTANEOUSLY with the run
    # budget; a connection/model limit can never be consumed by another
    # connection/model.
    scope_connection_id: Optional[str] = None
    scope_model_id: Optional[str] = None

    def scope_key(self) -> tuple[Optional[str], Optional[str]]:
        return (self.scope_connection_id, self.scope_model_id)

    def __post_init__(self):
        for name in ("max_cost_usd", "max_estimated_cost_per_call_usd"):
            validate_nonnegative_finite(getattr(self, name), name)
        for name in ("max_calls", "max_prompt_tokens", "max_completion_tokens", "max_attempts"):
            v = getattr(self, name)
            if v is not None and (isinstance(v, bool) or not isinstance(v, int) or v < 0):
                raise ValueError(f"{name} must be a non-negative integer or None, got {v!r}")
        validate_nonnegative_finite(self.timeout_seconds, "timeout_seconds", allow_none=False)
        if self.timeout_seconds <= 0:
            raise ValueError("timeout_seconds must be > 0")
        if not isinstance(self.max_retries, int) or self.max_retries < 0:
            raise ValueError("max_retries must be a non-negative integer")
        if self.unknown_cost_policy not in ("block", "allow"):
            raise ValueError(f"unknown_cost_policy must be 'block' or 'allow', got {self.unknown_cost_policy!r}")


class BudgetExceededError(RuntimeError):
    """Raised when a configured budget limit would be exceeded."""


class UnknownCostError(BudgetExceededError):
    """Raised when cost is unknown and policy forbids unpriced calls."""
