"""Provider registry: env-driven configuration and role assignment.

Env scheme (all optional; missing key => NOT CONFIGURED):
  GEPA_STUDIO_PROVIDER_<NAME>_API_KEY     — API key (secret, never logged)
  GEPA_STUDIO_PROVIDER_<NAME>_BASE_URL    — custom base URL (OpenAI-compatible)
  GEPA_STUDIO_PROVIDER_<NAME>_MODEL       — default model id
  GEPA_STUDIO_ROLE_<ROLE>                 — "<provider>:<model>" binding, e.g.
                                            GEPA_STUDIO_ROLE_REFLECTION_MODEL=deepseek:deepseek-chat

Known providers are declared in KNOWN_PROVIDERS with their protocol type.
Only "openai_compatible" has a live adapter at this stage; providers with
proprietary protocols are declared with adapter="custom_required" and can
never report more than NOT CONFIGURED until an adapter is implemented.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Optional

from .errors import UnknownModelError
from .types import (
    CapabilitySet,
    Modality,
    ModelPrice,
    ModelRole,
    ProviderConfig,
    ProviderStatus,
    RoleAssignment,
)
from .providers.base import BaseProvider
from .providers.mock import MockProvider
from .providers.openai_compatible import OpenAICompatibleProvider

TEXT_ONLY = CapabilitySet(declared=frozenset({Modality.TEXT, Modality.STREAMING}))


@dataclass(frozen=True)
class ProviderSpec:
    """Static declaration of a known provider."""

    name: str
    protocol: str  # "openai_compatible" | "custom_required"
    base_url: Optional[str]
    default_model: Optional[str]
    api_key_env: str
    capabilities: CapabilitySet
    price_input_per_1m: Optional[float]
    price_output_per_1m: Optional[float]
    docs_url: Optional[str]
    notes: str = ""
    auth_style: str = "bearer"  # "bearer" | "x_api_key" | "custom_header" | "none"
    default_headers: dict = field(default_factory=dict)  # e.g. anthropic-version
    auth_header_name: Optional[str] = None  # for custom_header style


# ---------------------------------------------------------------------------
# Per-MODEL declared prices (revision 3).
#
# A price belongs to ONE specific model id — never inherited by another model.
# create(provider, model="X") resolves the price for X only; if X has no
# entry, the price is UNKNOWN and paid calls are blocked by default until the
# user explicitly provides one. Provenance (source + declaration date) is
# stored and surfaced; a declared price is NOT verified billing — a live
# generation confirms token counts (usage), never the price.
# ---------------------------------------------------------------------------
MODEL_PRICES: dict[str, dict[str, ModelPrice]] = {
    "openai": {
        "gpt-4o-mini": ModelPrice(
            0.15, 0.60,
            source="https://openai.com/api/pricing",
            declared_at="2026-12-23",
            notes="Declared from public pricing page; unverified by invoice.",
        ),
    },
    "deepseek": {
        "deepseek-chat": ModelPrice(
            0.27, 1.10,
            source="https://api-docs.deepseek.com/quick_start/pricing",
            declared_at="2026-12-23",
            notes="Declared; unverified by invoice.",
        ),
    },
    "mistral": {
        "mistral-small-latest": ModelPrice(
            0.15, 0.60,
            source="https://docs.mistral.ai/inference/pricing",
            declared_at="2026-12-23",
            notes="Declared from official docs; unverified by invoice.",
        ),
    },
}


def price_for_model(provider: str, model: str) -> Optional[ModelPrice]:
    """Resolve the declared price for ONE specific model; None = unknown."""
    return MODEL_PRICES.get(provider, {}).get(model)


KNOWN_PROVIDERS: dict[str, ProviderSpec] = {
    "openai": ProviderSpec(
        name="openai", protocol="openai_compatible",
        base_url="https://api.openai.com/v1",
        default_model="gpt-4o-mini",
        api_key_env="GEPA_STUDIO_PROVIDER_OPENAI_API_KEY",
        capabilities=CapabilitySet(declared=frozenset({
            Modality.TEXT, Modality.IMAGE_INPUT, Modality.STRUCTURED_OUTPUT,
            Modality.STREAMING, Modality.TOOL_CALLING,
        })),
        price_input_per_1m=0.15, price_output_per_1m=0.60,
        docs_url="https://platform.openai.com/docs",
        notes="Capabilities/prices are declarations, unverified until live test.",
    ),
    "deepseek": ProviderSpec(
        name="deepseek", protocol="openai_compatible",
        base_url="https://api.deepseek.com/v1",
        default_model="deepseek-chat",
        api_key_env="GEPA_STUDIO_PROVIDER_DEEPSEEK_API_KEY",
        capabilities=TEXT_ONLY.with_declared(Modality.STRUCTURED_OUTPUT, Modality.TOOL_CALLING),
        price_input_per_1m=0.27, price_output_per_1m=1.10,
        docs_url="https://api-docs.deepseek.com",
        notes="OpenAI-compatible endpoint. Prices unverified.",
    ),
    "mistral": ProviderSpec(
        name="mistral", protocol="openai_compatible",
        base_url="https://api.mistral.ai/v1",
        default_model="mistral-small-latest",
        api_key_env="GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY",
        capabilities=TEXT_ONLY.with_declared(Modality.TOOL_CALLING, Modality.STRUCTURED_OUTPUT),
        # Declared from https://docs.mistral.ai/inference/pricing (2026-12):
        # mistral-small-latest = $0.15/1M input, $0.60/1M output.
        # Still UNVERIFIED by a live call; verified after first live test.
        price_input_per_1m=0.15, price_output_per_1m=0.60,
        docs_url="https://docs.mistral.ai",
        notes="OpenAI-compatible endpoint. Prices declared from official docs "
              "(mistral-small-latest), unverified until live test. Rate limits are "
              "per-organization and tier-dependent — see Admin Panel › API › Rate limits.",
    ),
    "qwen": ProviderSpec(
        name="qwen", protocol="openai_compatible",
        base_url="https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        default_model="qwen-plus",
        api_key_env="GEPA_STUDIO_PROVIDER_QWEN_API_KEY",
        capabilities=TEXT_ONLY.with_declared(Modality.STRUCTURED_OUTPUT, Modality.TOOL_CALLING),
        price_input_per_1m=None, price_output_per_1m=None,
        docs_url="https://www.alibabacloud.com/help/en/dashscope",
        notes="DashScope compatible-mode endpoint. Prices unknown.",
    ),
    "glm": ProviderSpec(
        name="glm", protocol="openai_compatible",
        base_url="https://open.bigmodel.cn/api/paas/v4/",
        default_model="glm-4-flash",
        api_key_env="GEPA_STUDIO_PROVIDER_GLM_API_KEY",
        capabilities=TEXT_ONLY,
        price_input_per_1m=None, price_output_per_1m=None,
        docs_url="https://open.bigmodel.cn/dev/api",
        notes="Zhipu AI OpenAI-compatible endpoint. Prices unknown.",
    ),
    "kimi": ProviderSpec(
        name="kimi", protocol="openai_compatible",
        base_url="https://api.moonshot.cn/v1",
        default_model="moonshot-v1-8k",
        api_key_env="GEPA_STUDIO_PROVIDER_KIMI_API_KEY",
        capabilities=TEXT_ONLY,
        price_input_per_1m=None, price_output_per_1m=None,
        docs_url="https://platform.moonshot.cn/docs",
        notes="Moonshot OpenAI-compatible endpoint. Prices unknown.",
    ),
    "minimax": ProviderSpec(
        name="minimax", protocol="openai_compatible",
        base_url="https://api.minimax.chat/v1",
        default_model="MiniMax-M2",
        api_key_env="GEPA_STUDIO_PROVIDER_MINIMAX_API_KEY",
        capabilities=TEXT_ONLY,
        price_input_per_1m=None, price_output_per_1m=None,
        docs_url="https://platform.minimaxi.com/document",
        notes="OpenAI-compatible endpoint. Prices unknown.",
    ),
    "openrouter": ProviderSpec(
        name="openrouter", protocol="openai_compatible",
        base_url="https://openrouter.ai/api/v1",
        default_model="openai/gpt-4o-mini",
        api_key_env="GEPA_STUDIO_PROVIDER_OPENROUTER_API_KEY",
        capabilities=TEXT_ONLY.with_declared(Modality.STRUCTURED_OUTPUT, Modality.TOOL_CALLING),
        price_input_per_1m=None, price_output_per_1m=None,
        docs_url="https://openrouter.ai/docs",
        notes="Multi-model gateway; per-model prices vary — cost recorded as None.",
    ),
    "anthropic": ProviderSpec(
        name="anthropic", protocol="openai_compatible",
        base_url="https://api.anthropic.com/v1/",
        default_model="claude-sonnet-4-5",
        api_key_env="GEPA_STUDIO_PROVIDER_ANTHROPIC_API_KEY",
        capabilities=TEXT_ONLY.with_declared(Modality.IMAGE_INPUT, Modality.TOOL_CALLING, Modality.STRUCTURED_OUTPUT),
        price_input_per_1m=None, price_output_per_1m=None,
        docs_url="https://docs.anthropic.com",
        notes="Anthropic OpenAI-compatibility layer (x-api-key auth). Compat mode has "
              "limitations vs native Messages API — unverified until live test. "
              "Prices unknown — cost recorded as None (blocked by default policy).",
        auth_style="x_api_key",
        default_headers={"anthropic-version": "2023-06-01"},
    ),
    "gemini": ProviderSpec(
        name="gemini", protocol="openai_compatible",
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
        default_model="gemini-2.0-flash",
        api_key_env="GEPA_STUDIO_PROVIDER_GEMINI_API_KEY",
        capabilities=TEXT_ONLY.with_declared(Modality.IMAGE_INPUT, Modality.VIDEO_INPUT, Modality.AUDIO_INPUT, Modality.TOOL_CALLING, Modality.STRUCTURED_OUTPUT),
        price_input_per_1m=None, price_output_per_1m=None,
        docs_url="https://ai.google.dev/gemini-api/docs/openai",
        notes="Google Gemini OpenAI-compatibility endpoint (Bearer with Google API key). "
              "Multimodal input declared by Google docs — unverified until live test. "
              "Prices unknown — cost recorded as None (blocked by default policy).",
        auth_style="bearer",
    ),
    "groq": ProviderSpec(
        name="groq", protocol="openai_compatible",
        base_url="https://api.groq.com/openai/v1",
        default_model="llama-3.3-70b-versatile",
        api_key_env="GEPA_STUDIO_PROVIDER_GROQ_API_KEY",
        capabilities=TEXT_ONLY.with_declared(Modality.TOOL_CALLING, Modality.STRUCTURED_OUTPUT),
        price_input_per_1m=None, price_output_per_1m=None,
        docs_url="https://console.groq.com/docs",
        notes="Groq OpenAI-compatible endpoint (Bearer). Prices unknown — "
              "cost recorded as None (blocked by default policy).",
        auth_style="bearer",
    ),
    # --- Proprietary protocols: adapter NOT implemented at this stage ---
    "gigachat": ProviderSpec(
        name="gigachat", protocol="custom_required",
        base_url=None, default_model="GigaChat-2",
        api_key_env="GEPA_STUDIO_PROVIDER_GIGACHAT_API_KEY",
        capabilities=CapabilitySet(),
        price_input_per_1m=None, price_output_per_1m=None,
        docs_url="https://developers.sber.ru/docs/ru/gigachat/api/overview",
        notes="Proprietary protocol (not OpenAI-compatible). Custom adapter required. "
              "Status can never exceed NOT CONFIGURED until adapter is implemented.",
    ),
    "yandexgpt": ProviderSpec(
        name="yandexgpt", protocol="custom_required",
        base_url=None, default_model="yandexgpt/latest",
        api_key_env="GEPA_STUDIO_PROVIDER_YANDEXGPT_API_KEY",
        capabilities=CapabilitySet(),
        price_input_per_1m=None, price_output_per_1m=None,
        docs_url="https://yandex.cloud/ru/docs/foundation-models/",
        notes="Proprietary Yandex Cloud protocol + folder_id. Custom adapter required. "
              "Status can never exceed NOT CONFIGURED until adapter is implemented.",
    ),
}


def _env(name: str) -> Optional[str]:
    value = os.environ.get(name, "").strip()
    return value or None


class ProviderRegistry:
    """Builds providers from env and assigns roles."""

    def __init__(self, env: Optional[dict[str, str]] = None):
        # env override exists for tests; production uses os.environ
        self._env = env if env is not None else os.environ
        self._custom_specs: dict[str, ProviderSpec] = {}

    def _get(self, name: str) -> Optional[str]:
        value = self._env.get(name, "").strip()
        return value or None

    # ------------------------------------------------------------------
    # Runtime provider registration (owner requirement)
    # ------------------------------------------------------------------

    def register_provider(self, spec: ProviderSpec) -> None:
        """Register an additional provider at runtime (e.g. from UI/config).

        Registered specs behave exactly like built-in ones. A spec whose
        protocol is "custom_required" can never exceed NOT CONFIGURED.
        """
        if not spec.name or not spec.protocol:
            raise ValueError("ProviderSpec requires name and protocol")
        self._custom_specs[spec.name] = spec

    def spec(self, name: str) -> ProviderSpec:
        if name in self._custom_specs:
            return self._custom_specs[name]
        if name not in KNOWN_PROVIDERS:
            raise UnknownModelError(
                f"Unknown provider '{name}'. Known: {sorted(KNOWN_PROVIDERS)}"
            )
        return KNOWN_PROVIDERS[name]

    def all_specs(self) -> dict[str, ProviderSpec]:
        return {**KNOWN_PROVIDERS, **self._custom_specs}

    def status_of(self, name: str) -> ProviderStatus:
        spec = self.spec(name)
        if spec.protocol == "custom_required":
            return ProviderStatus.NOT_CONFIGURED
        return (
            ProviderStatus.CONFIGURED
            if self._get(spec.api_key_env)
            else ProviderStatus.NOT_CONFIGURED
        )

    def all_statuses(self) -> dict[str, ProviderStatus]:
        return {name: self.status_of(name) for name in self.all_specs()}

    def create(
        self,
        name: str,
        *,
        model: Optional[str] = None,
        role: Optional[ModelRole] = None,
        budget=None,
        tracker=None,
    ) -> BaseProvider:
        spec = self.spec(name)
        if spec.protocol == "custom_required":
            raise UnknownModelError(
                f"Provider '{name}' uses a proprietary protocol and has no adapter "
                f"at this stage. Status: NOT CONFIGURED. {spec.notes}"
            )
        api_key = self._get(spec.api_key_env)
        base_url = self._get(f"GEPA_STUDIO_PROVIDER_{name.upper()}_BASE_URL") or spec.base_url
        model_id = (
            model
            or self._get(f"GEPA_STUDIO_PROVIDER_{name.upper()}_MODEL")
            or spec.default_model
        )
        # Revision 3: price is resolved for the SPECIFIC model id only.
        # Changing Model ID never inherits another model's price; without a
        # matching entry the price is UNKNOWN (paid calls blocked by default).
        price = price_for_model(spec.name, model_id) if model_id else None
        if price is None and model_id == spec.default_model:
            # Fall back to the spec-level declared price only when it belongs
            # to the default model itself (kept for catalog compatibility).
            if spec.price_input_per_1m is not None and spec.price_output_per_1m is not None:
                price = ModelPrice(
                    spec.price_input_per_1m, spec.price_output_per_1m,
                    source=spec.docs_url or "catalog",
                    declared_at="2026-12-23",
                    notes="Spec-level declared price for the default model.",
                )
        config = ProviderConfig(
            name=spec.name,
            base_url=base_url,
            default_model=model_id,
            api_key_env=spec.api_key_env,
            capabilities=spec.capabilities,
            price_input_per_1m=price.input_per_1m if price else None,
            price_output_per_1m=price.output_per_1m if price else None,
            price_source=price.source if price else None,
            price_declared_at=price.declared_at if price else None,
            docs_url=spec.docs_url,
            notes=spec.notes,
            auth_style=spec.auth_style,
            default_headers=dict(spec.default_headers),
            auth_header_name=spec.auth_header_name,
        )
        return OpenAICompatibleProvider(
            config,
            api_key=api_key,
            model=model_id,
            base_url=base_url,
            budget=budget,
            role=role,
            tracker=tracker,
        )

    def create_mock(self, **kwargs) -> MockProvider:
        return MockProvider(**kwargs)

    # ------------------------------------------------------------------
    # Role assignment
    # ------------------------------------------------------------------

    def role_assignment(self, role: ModelRole) -> Optional[RoleAssignment]:
        """Read GEPA_STUDIO_ROLE_<ROLE> as '<provider>:<model>'."""
        raw = self._get(f"GEPA_STUDIO_ROLE_{role.value.upper()}")
        if not raw:
            return None
        if ":" not in raw:
            raise ValueError(
                f"GEPA_STUDIO_ROLE_{role.value.upper()} must be '<provider>:<model>', "
                f"got '{raw}'"
            )
        provider, model = raw.split(":", 1)
        self.spec(provider)  # validates provider name
        return RoleAssignment(role=role, provider=provider.strip(), model=model.strip())

    def create_for_role(self, role: ModelRole, *, budget=None, tracker=None) -> BaseProvider:
        assignment = self.role_assignment(role)
        if assignment is None:
            raise UnknownModelError(
                f"Role '{role.value}' is not assigned. Set "
                f"GEPA_STUDIO_ROLE_{role.value.upper()}=<provider>:<model>"
            )
        return self.create(
            assignment.provider, model=assignment.model,
            role=role, budget=budget, tracker=tracker,
        )
