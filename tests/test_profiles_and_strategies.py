"""Tests for the Model Profile Registry and strategies."""

from __future__ import annotations

from datetime import date

import pytest

from gepa_studio.errors import UnknownModelError
from gepa_studio.profiles import (
    InputKind,
    ModelProfile,
    ModelProfileRegistry,
    ProfileStatus,
    STUB_PROFILES,
)
from gepa_studio.strategies import (
    EvaluationTarget,
    StrategyLevel,
    STRATEGIES,
    get_strategy,
)


# ============================================================================
# Model Profile Registry
# ============================================================================

class TestModelProfileRegistry:
    def make_registry(self) -> ModelProfileRegistry:
        reg = ModelProfileRegistry()
        for p in STUB_PROFILES:
            reg.register(p)
        return reg

    def test_stub_profiles_are_structurally_valid(self):
        for p in STUB_PROFILES:
            assert p.validate() == [], f"{p.profile_id}: {p.validate()}"

    def test_all_stubs_marked_stub_not_tested(self):
        """Honesty: no stub may claim DOCUMENTED or TESTED status."""
        for p in STUB_PROFILES:
            assert p.status is ProfileStatus.STUB

    def test_register_and_get(self):
        reg = self.make_registry()
        profile = reg.get("stub-text-to-video")
        assert profile.model_id == "<t2v-model-id>"

    def test_unknown_profile_raises(self):
        reg = self.make_registry()
        with pytest.raises(UnknownModelError):
            reg.get("nonexistent")

    def test_find_by_input_kind(self):
        reg = self.make_registry()
        video_profiles = reg.find_by_input(InputKind.VIDEO)
        # At this stage no stub accepts video input (generation models take text/image)
        image_profiles = reg.find_by_input(InputKind.IMAGE)
        assert len(image_profiles) >= 2  # image-edit, image-to-video, captioning

    def test_invalid_profile_rejected(self):
        reg = ModelProfileRegistry()
        bad = ModelProfile(
            profile_id="", model_id="m", purpose="p",
            input_kinds=frozenset({InputKind.TEXT}),
            prompt_format="f", supported_languages=frozenset({"en"}),
        )
        with pytest.raises(ValueError):
            reg.register(bad)

    def test_profile_has_all_required_fields(self):
        """Every profile carries the full field set required by the spec."""
        required = {
            "profile_id", "model_id", "purpose", "input_kinds", "prompt_format",
            "supported_languages", "composition_rules", "motion_rules",
            "supported_parameters", "limitations", "negative_prompt_support",
            "docs_url", "profile_date", "profile_version", "status",
        }
        for p in STUB_PROFILES:
            for field_name in required:
                assert hasattr(p, field_name), f"{p.profile_id} missing {field_name}"
            assert isinstance(p.profile_date, date)
            assert p.profile_version

    def test_summary_counts(self):
        reg = self.make_registry()
        summary = reg.summary()
        assert summary.get("STUB", 0) == len(STUB_PROFILES)


# ============================================================================
# Strategies QUICK / PRO / DEEP
# ============================================================================

class TestStrategies:
    def test_three_strategies_defined(self):
        assert set(STRATEGIES) == {
            StrategyLevel.QUICK, StrategyLevel.PRO, StrategyLevel.DEEP,
        }

    def test_quick_no_gepa_no_claims(self):
        spec = get_strategy(StrategyLevel.QUICK)
        assert spec.uses_gepa_optimization is False
        assert spec.allows_improvement_claim is False

    def test_pro_uses_gepa_text_level_only(self):
        spec = get_strategy(StrategyLevel.PRO)
        assert spec.uses_gepa_optimization is True
        assert spec.evaluation_target is EvaluationTarget.PROMPT_TEXT
        assert "May NOT claim" in spec.claim_rules

    def test_deep_generated_result_and_budget_confirmation(self):
        spec = get_strategy(StrategyLevel.DEEP)
        assert spec.evaluation_target is EvaluationTarget.GENERATED_RESULT
        assert spec.require_budget_confirmation is True

    def test_only_deep_evaluates_generated_results(self):
        for level, spec in STRATEGIES.items():
            if spec.evaluation_target is EvaluationTarget.GENERATED_RESULT:
                assert level is StrategyLevel.DEEP

    def test_pro_and_deep_have_metric_call_limits(self):
        assert get_strategy(StrategyLevel.PRO).default_max_metric_calls == 10
        assert get_strategy(StrategyLevel.DEEP).default_max_metric_calls == 10

    def test_video_generation_requires_budget_confirmation(self):
        """DEEP (the only strategy that generates media) requires confirmation."""
        deep = get_strategy(StrategyLevel.DEEP)
        assert deep.require_budget_confirmation is True
