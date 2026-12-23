"""Autonomous tests for the Provider Manager.

No network calls, no real API keys. Uses MockProvider and env overrides.
"""

from __future__ import annotations

import pytest

from gepa_studio.errors import (
    AuthenticationError,
    ModalityNotSupportedError,
    ProviderError,
    RateLimitError,
    UnknownModelError,
)
from gepa_studio.gepa_bridge import GepaReflectionLM, GepaTaskLM
from gepa_studio.pricing import CostTracker, compute_cost_usd
from gepa_studio.providers.mock import MockProvider
from gepa_studio.registry import KNOWN_PROVIDERS, ProviderRegistry
from gepa_studio.types import (
    BudgetConfig,
    BudgetExceededError,
    CapabilitySet,
    Modality,
    ModelRole,
    ProviderConfig,
    ProviderStatus,
)


# ============================================================================
# Provider statuses — honesty of NOT CONFIGURED
# ============================================================================

class TestProviderStatuses:
    def test_all_known_providers_declared(self):
        expected = {
            "openai", "deepseek", "mistral", "qwen", "glm",
            "kimi", "minimax", "openrouter", "gigachat", "yandexgpt",
        }
        assert expected <= set(KNOWN_PROVIDERS)

    def test_no_key_means_not_configured(self):
        reg = ProviderRegistry(env={})
        for name in KNOWN_PROVIDERS:
            assert reg.status_of(name) is ProviderStatus.NOT_CONFIGURED

    def test_key_means_configured_not_tested(self):
        reg = ProviderRegistry(env={"GEPA_STUDIO_PROVIDER_DEEPSEEK_API_KEY": "sk-test"})
        assert reg.status_of("deepseek") is ProviderStatus.CONFIGURED
        # CONFIGURED is not TESTED — no live call happened
        assert reg.status_of("deepseek") is not ProviderStatus.TESTED

    def test_custom_protocol_providers_never_configured(self):
        reg = ProviderRegistry(env={
            "GEPA_STUDIO_PROVIDER_GIGACHAT_API_KEY": "key",
            "GEPA_STUDIO_PROVIDER_YANDEXGPT_API_KEY": "key",
        })
        # Even with a key, proprietary-protocol providers stay NOT CONFIGURED
        assert reg.status_of("gigachat") is ProviderStatus.NOT_CONFIGURED
        assert reg.status_of("yandexgpt") is ProviderStatus.NOT_CONFIGURED

    def test_create_custom_protocol_raises(self):
        reg = ProviderRegistry(env={"GEPA_STUDIO_PROVIDER_GIGACHAT_API_KEY": "key"})
        with pytest.raises(UnknownModelError):
            reg.create("gigachat")

    def test_unknown_provider_raises(self):
        reg = ProviderRegistry(env={})
        with pytest.raises(UnknownModelError):
            reg.spec("nonexistent")


# ============================================================================
# Provider construction from env
# ============================================================================

class TestProviderConstruction:
    def test_openai_compatible_from_env(self):
        reg = ProviderRegistry(env={
            "GEPA_STUDIO_PROVIDER_DEEPSEEK_API_KEY": "sk-test",
            "GEPA_STUDIO_PROVIDER_DEEPSEEK_MODEL": "deepseek-reasoner",
            "GEPA_STUDIO_PROVIDER_DEEPSEEK_BASE_URL": "https://example.com/v1",
        })
        provider = reg.create("deepseek")
        assert provider.api_key == "sk-test"
        assert provider.model == "deepseek-reasoner"
        assert provider._base_url == "https://example.com/v1"
        assert provider.status is ProviderStatus.CONFIGURED

    def test_default_model_used_when_env_absent(self):
        reg = ProviderRegistry(env={"GEPA_STUDIO_PROVIDER_DEEPSEEK_API_KEY": "sk"})
        provider = reg.create("deepseek")
        assert provider.model == "deepseek-chat"

    def test_missing_key_provider_not_configured(self):
        reg = ProviderRegistry(env={})
        provider = reg.create("deepseek")
        assert provider.status is ProviderStatus.NOT_CONFIGURED
        with pytest.raises(AuthenticationError):
            provider.require_configured()


# ============================================================================
# Role assignment
# ============================================================================

class TestRoleAssignment:
    def test_all_six_roles_exist(self):
        assert {r.value for r in ModelRole} == {
            "task_model", "reflection_model", "evaluator_model",
            "vision_model", "audio_model", "prompt_generator_model",
        }

    def test_role_assignment_parsing(self):
        reg = ProviderRegistry(env={
            "GEPA_STUDIO_ROLE_REFLECTION_MODEL": "deepseek:deepseek-reasoner",
        })
        assignment = reg.role_assignment(ModelRole.REFLECTION)
        assert assignment is not None
        assert assignment.provider == "deepseek"
        assert assignment.model == "deepseek-reasoner"
        assert assignment.role is ModelRole.REFLECTION

    def test_role_unassigned_raises(self):
        reg = ProviderRegistry(env={})
        assert reg.role_assignment(ModelRole.TASK) is None
        with pytest.raises(UnknownModelError):
            reg.create_for_role(ModelRole.TASK)

    def test_malformed_role_assignment_raises(self):
        reg = ProviderRegistry(env={"GEPA_STUDIO_ROLE_TASK_MODEL": "no-colon-here"})
        with pytest.raises(ValueError):
            reg.role_assignment(ModelRole.TASK)

    def test_roles_are_independent(self):
        """Different roles can point to different providers."""
        reg = ProviderRegistry(env={
            "GEPA_STUDIO_PROVIDER_DEEPSEEK_API_KEY": "k1",
            "GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY": "k2",
            "GEPA_STUDIO_ROLE_TASK_MODEL": "deepseek:deepseek-chat",
            "GEPA_STUDIO_ROLE_REFLECTION_MODEL": "mistral:mistral-small-latest",
        })
        task = reg.create_for_role(ModelRole.TASK)
        reflection = reg.create_for_role(ModelRole.REFLECTION)
        assert task.config.name == "deepseek"
        assert reflection.config.name == "mistral"
        assert task.role is ModelRole.TASK
        assert reflection.role is ModelRole.REFLECTION

    def test_same_provider_different_models_per_role_one_key(self):
        """Owner requirement: one Mistral key, different models per role."""
        reg = ProviderRegistry(env={
            "GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY": "one-key",
            "GEPA_STUDIO_ROLE_TASK_MODEL": "mistral:mistral-small-latest",
            "GEPA_STUDIO_ROLE_REFLECTION_MODEL": "mistral:mistral-medium-latest",
            "GEPA_STUDIO_ROLE_EVALUATOR_MODEL": "mistral:mistral-small-latest",
        })
        task = reg.create_for_role(ModelRole.TASK)
        reflection = reg.create_for_role(ModelRole.REFLECTION)
        evaluator = reg.create_for_role(ModelRole.EVALUATOR)
        assert task.model == "mistral-small-latest"
        assert reflection.model == "mistral-medium-latest"
        assert evaluator.model == "mistral-small-latest"
        # All share the same single API key
        assert task.api_key == reflection.api_key == evaluator.api_key == "one-key"
        # Mistral declared prices enable cost enforcement
        assert task.config.price_input_per_1m == 0.15
        assert task.config.price_output_per_1m == 0.60


# ============================================================================
# Capabilities and modality checking
# ============================================================================

class TestCapabilities:
    def test_capability_set_supports(self):
        caps = CapabilitySet(declared=frozenset({Modality.TEXT}))
        assert caps.supports(Modality.TEXT)
        assert not caps.supports(Modality.IMAGE_INPUT)
        assert not caps.supports(Modality.TEXT, require_verified=True)

    def test_verified_requires_live_marking(self):
        caps = CapabilitySet(declared=frozenset({Modality.TEXT}))
        verified = caps.with_verified(Modality.TEXT)
        assert verified.supports(Modality.TEXT, require_verified=True)

    def test_require_modality_raises_for_undeclared(self):
        provider = MockProvider()
        provider.config = ProviderConfig(
            name="mock",
            capabilities=CapabilitySet(declared=frozenset({Modality.TEXT})),
        )
        with pytest.raises(ModalityNotSupportedError):
            provider.require_modality(Modality.VIDEO_GENERATION)

    def test_require_modality_passes_for_declared(self):
        provider = MockProvider()
        provider.config = ProviderConfig(
            name="mock",
            capabilities=CapabilitySet(declared=frozenset({Modality.TEXT})),
        )
        provider.require_modality(Modality.TEXT)  # no raise


# ============================================================================
# Cost accounting and budgets
# ============================================================================

class TestCostAccounting:
    def test_compute_cost_known_prices(self):
        cost = compute_cost_usd(1_000_000, 500_000, 1.0, 2.0)
        assert cost == pytest.approx(2.0)

    def test_compute_cost_unknown_price_returns_none(self):
        assert compute_cost_usd(100, 100, None, 2.0) is None
        assert compute_cost_usd(100, 100, 1.0, None) is None

    def test_mock_provider_records_usage(self):
        provider = MockProvider(prompt_tokens=100, completion_tokens=50)
        provider.chat([{"role": "user", "content": "hi"}])
        summary = provider.tracker.summary()
        assert summary["calls"] == 1
        assert summary["prompt_tokens"] == 100
        assert summary["completion_tokens"] == 50
        # mock prices: 1.0/2.0 per 1M
        assert summary["total_cost_usd"] == pytest.approx(
            (100 * 1.0 + 50 * 2.0) / 1_000_000
        )

    def test_unknown_price_cost_is_none(self):
        """Unknown price is NEVER treated as free (owner requirement 2026-12-23).

        Semantics changed vs earlier stage: default policy now BLOCKS unpriced
        calls (UnknownCostError); explicit opt-in policy="allow" permits them
        and records cost as None.
        """
        from gepa_studio.types import UnknownCostError

        config = ProviderConfig(name="mock", price_input_per_1m=None, price_output_per_1m=None)
        # Default policy: block
        provider = MockProvider(config=config)
        with pytest.raises(UnknownCostError):
            provider.chat([{"role": "user", "content": "hi"}])
        # Explicit opt-in: allow
        budget = BudgetConfig(unknown_cost_policy="allow")
        provider2 = MockProvider(config=config, budget=budget)
        provider2.chat([{"role": "user", "content": "hi"}])
        assert provider2.tracker.total_cost_usd is None

    def test_budget_max_calls_enforced(self):
        budget = BudgetConfig(max_calls=2)
        provider = MockProvider(budget=budget)
        provider.chat([{"role": "user", "content": "1"}])
        provider.chat([{"role": "user", "content": "2"}])
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "3"}])

    def test_budget_max_cost_enforced(self):
        """Predicted cost is checked BEFORE sending (owner requirement 2026-12-23).

        Semantics changed vs earlier stage: pre-flight estimation now blocks a
        call whose projected spend exceeds the budget BEFORE any request is
        sent (previously the first call succeeded and only the second failed).
        """
        budget = BudgetConfig(max_cost_usd=0.0000001)
        provider = MockProvider(budget=budget, prompt_tokens=1000, completion_tokens=1000)
        # First call is already blocked pre-flight: projected spend exceeds limit
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "1"}])
        assert provider.tracker.call_count == 0  # nothing was sent

    def test_budget_max_cost_enforced_after_spend(self):
        """Accumulated spend blocks later calls via pre-flight projection.

        Mock prices 1.0/2.0 per 1M; a tiny message estimates ~5e-6 USD and
        records ~3e-6 USD actual. With a 6e-6 budget the first call fits
        (projected 5e-6) but the second does not (3e-6 spent + 5e-6 estimate).
        """
        budget = BudgetConfig(max_cost_usd=0.000006)
        provider = MockProvider(budget=budget, prompt_tokens=1, completion_tokens=1)
        provider.chat([{"role": "user", "content": "a"}])
        assert provider.tracker.call_count == 1
        with pytest.raises(BudgetExceededError):
            provider.chat([{"role": "user", "content": "b"}])
        assert provider.tracker.call_count == 1  # second call never sent

    def test_failed_calls_are_recorded(self):
        provider = MockProvider(fail_with="auth")
        with pytest.raises(AuthenticationError):
            provider.chat([{"role": "user", "content": "hi"}])
        assert provider.tracker.call_count == 1
        record = provider.tracker.records[0]
        assert record.success is False
        assert record.error_kind == "AuthenticationError"


# ============================================================================
# Error handling
# ============================================================================

class TestErrorHandling:
    @pytest.mark.parametrize("kind,exc", [
        ("rate_limit", RateLimitError),
        ("auth", AuthenticationError),
        ("server", ProviderError),
        ("timeout", ProviderError),
    ])
    def test_failure_injection(self, kind, exc):
        provider = MockProvider(fail_with=kind)
        with pytest.raises(exc):
            provider.chat([{"role": "user", "content": "hi"}])

    def test_retryable_flags(self):
        assert RateLimitError("x").retryable is True
        assert AuthenticationError("x").retryable is False

    def test_auth_error_not_retried_by_retry_predicate(self):
        """The retry predicate used by the adapter only retries retryable errors."""
        def should_retry(e: Exception) -> bool:
            # Same predicate as in OpenAICompatibleProvider._call retry policy
            return isinstance(e, ProviderError) and e.retryable

        assert should_retry(AuthenticationError("x")) is False
        assert should_retry(RateLimitError("x")) is True


# ============================================================================
# GEPA bridge
# ============================================================================

class TestGepaBridge:
    def test_reflection_lm_accepts_string_prompt(self):
        provider = MockProvider(response_text="improved prompt")
        lm = GepaReflectionLM(provider)
        result = lm("You are a helpful assistant.")
        assert result == "improved prompt"
        # string prompt converted to a user message
        assert provider.calls[0] == [{"role": "user", "content": "You are a helpful assistant."}]

    def test_reflection_lm_accepts_message_list(self):
        provider = MockProvider(response_text="ok")
        lm = GepaReflectionLM(provider)
        messages = [{"role": "system", "content": "sys"}, {"role": "user", "content": "usr"}]
        assert lm(messages) == "ok"
        assert provider.calls[0] == messages

    def test_task_lm_accepts_messages(self):
        provider = MockProvider(response_text="answer")
        lm = GepaTaskLM(provider)
        messages = [{"role": "system", "content": "s"}, {"role": "user", "content": "u"}]
        assert lm(messages) == "answer"

    def test_bridge_satisfies_gepa_protocols(self):
        """Structural check against GEPA 0.1.4 protocols."""
        from gepa.proposer.reflective_mutation.base import LanguageModel
        from gepa.adapters.default_adapter.default_adapter import ChatCompletionCallable

        provider = MockProvider()
        reflection = GepaReflectionLM(provider)
        task = GepaTaskLM(provider)
        # Protocol methods exist with compatible signatures
        assert callable(reflection)
        assert callable(task)
        # LanguageModel: __call__(prompt: str | list[dict]) -> str
        assert isinstance(reflection("p"), str)
        assert isinstance(reflection([{"role": "user", "content": "p"}]), str)
        # ChatCompletionCallable: __call__(messages) -> str
        assert isinstance(task([{"role": "user", "content": "p"}]), str)

    def test_bridge_meters_calls(self):
        provider = MockProvider(prompt_tokens=10, completion_tokens=5)
        lm = GepaReflectionLM(provider)
        lm("prompt")
        lm("prompt2")
        assert provider.tracker.call_count == 2

    def test_bridge_propagates_budget_exhaustion(self):
        budget = BudgetConfig(max_calls=1)
        provider = MockProvider(budget=budget)
        lm = GepaTaskLM(provider)
        lm([{"role": "user", "content": "1"}])
        with pytest.raises(BudgetExceededError):
            lm([{"role": "user", "content": "2"}])


# ============================================================================
# Async interface
# ============================================================================

class TestAsyncInterface:
    def test_achat_mock(self):
        import asyncio

        provider = MockProvider(response_text="async response")
        result = asyncio.run(provider.achat([{"role": "user", "content": "hi"}]))
        assert result == "async response"
        assert provider.tracker.call_count == 1


class TestListModels:
    """Owner requirement: list models available to the API key."""

    def test_mock_list_models(self):
        provider = MockProvider(models=["mistral-small-latest", "mistral-medium-latest"])
        ids = provider.list_models()
        assert ids == ["mistral-small-latest", "mistral-medium-latest"]

    def test_list_models_records_zero_cost_call(self):
        """Revision 3 semantics: auxiliary calls are NOT recorded as free.

        Changed vs rev.2 (which expected cost_usd == 0.0): GET /models returns
        no usage, so the record keeps cost UNKNOWN (None) and is marked
        declared non-billable — zero cost is never invented.
        """
        from gepa_studio.types import CostState
        provider = MockProvider(models=["a", "b"])
        provider.list_models()
        record = provider.tracker.records[0]
        assert record.prompt_tokens == 0
        assert record.completion_tokens == 0
        assert record.cost_usd is None  # unknown, not free
        assert record.cost_state is CostState.UNKNOWN
        assert record.billable is False  # declared non-billable auxiliary
        assert record.success is True

    def test_list_models_not_configured_raises(self):
        from gepa_studio.providers.openai_compatible import OpenAICompatibleProvider
        from gepa_studio.registry import KNOWN_PROVIDERS

        spec = KNOWN_PROVIDERS["mistral"]
        config = ProviderConfig(
            name=spec.name, base_url=spec.base_url,
            default_model=spec.default_model, api_key_env=spec.api_key_env,
            capabilities=spec.capabilities,
        )
        provider = OpenAICompatibleProvider(config, api_key=None)
        with pytest.raises(AuthenticationError):
            provider.list_models()
