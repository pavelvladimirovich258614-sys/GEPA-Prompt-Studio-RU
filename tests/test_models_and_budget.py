"""Tests for ModelRegistry and the enhanced budget mechanism.

Owner requirements covered:
- multiple models per key, manual Model ID, API-fetched models
- enable/disable, primary selection, role assignment
- availability UNKNOWN until a real check
- FORBIDDEN automatic failover to paid fallbacks without user approval
- pre-flight cost estimates, reservations, unknown-cost policy, retry accounting
"""

from __future__ import annotations

import pytest

from gepa_studio.models import (
    Availability,
    FailoverNotAllowedError,
    FailoverPolicy,
    ModelRegistry,
)
from gepa_studio.pricing import CostTracker, compute_cost_usd, estimate_tokens
from gepa_studio.providers.mock import MockProvider
from gepa_studio.types import (
    BudgetConfig,
    BudgetExceededError,
    ModelRole,
    UnknownCostError,
)


# ============================================================================
# Model registry
# ============================================================================

class TestModelRegistry:
    def test_manual_model_add(self):
        reg = ModelRegistry()
        entry = reg.add_model("conn-1", "my-model-v1")
        assert entry.added_manually is True
        assert entry.availability is Availability.UNKNOWN  # never assumed

    def test_models_from_api_list(self):
        reg = ModelRegistry()
        entries = reg.add_models_from_api("conn-1", ["m1", "m2", "m3"])
        assert len(entries) == 3
        assert all(e.added_manually is False for e in entries)
        # Re-adding same list does not duplicate
        assert reg.add_models_from_api("conn-1", ["m1", "m2", "m3"]) == []
        assert len(reg.list_models("conn-1")) == 3

    def test_multiple_models_one_connection(self):
        reg = ModelRegistry()
        for m in ["a", "b", "c"]:
            reg.add_model("conn-1", m)
        assert len(reg.list_models("conn-1")) == 3

    def test_same_model_different_connections(self):
        reg = ModelRegistry()
        reg.add_model("conn-1", "shared-model")
        reg.add_model("conn-2", "shared-model")
        assert len(reg.list_models()) == 2

    def test_duplicate_model_rejected(self):
        reg = ModelRegistry()
        reg.add_model("conn-1", "m")
        with pytest.raises(ValueError):
            reg.add_model("conn-1", "m")

    def test_enable_disable(self):
        reg = ModelRegistry()
        reg.add_model("conn-1", "m1")
        reg.add_model("conn-1", "m2")
        reg.set_enabled("conn-1", "m2", False)
        enabled = reg.enabled_models("conn-1")
        assert [e.model_id for e in enabled] == ["m1"]

    def test_primary_selection(self):
        reg = ModelRegistry()
        reg.add_model("conn-1", "m1")
        reg.add_model("conn-1", "m2")
        reg.set_primary("conn-1", "m1")
        assert reg.primary_of("conn-1").model_id == "m1"
        reg.set_primary("conn-1", "m2")
        assert reg.primary_of("conn-1").model_id == "m2"
        # Only one primary at a time
        primaries = [e for e in reg.list_models("conn-1") if e.is_primary]
        assert len(primaries) == 1

    def test_role_assignment(self):
        reg = ModelRegistry()
        reg.add_model("conn-1", "task-model")
        reg.add_model("conn-1", "reflect-model")
        reg.assign_role("conn-1", "task-model", ModelRole.TASK)
        reg.assign_role("conn-1", "reflect-model", ModelRole.REFLECTION)
        assert [e.model_id for e in reg.models_for_role(ModelRole.TASK)] == ["task-model"]
        assert [e.model_id for e in reg.models_for_role(ModelRole.REFLECTION)] == ["reflect-model"]
        # Disabled models are excluded from role resolution
        reg.set_enabled("conn-1", "task-model", False)
        assert reg.models_for_role(ModelRole.TASK) == []

    def test_availability_unknown_until_checked(self):
        reg = ModelRegistry()
        reg.add_model("conn-1", "m")
        assert reg.get("conn-1", "m").availability is Availability.UNKNOWN
        reg.mark_availability("conn-1", "m", Availability.AVAILABLE)
        entry = reg.get("conn-1", "m")
        assert entry.availability is Availability.AVAILABLE
        assert entry.last_checked_at is not None

    def test_remove_model(self):
        reg = ModelRegistry()
        reg.add_model("conn-1", "m")
        reg.remove_model("conn-1", "m")
        with pytest.raises(KeyError):
            reg.get("conn-1", "m")


# ============================================================================
# Failover safety lock
# ============================================================================

class TestFailoverLock:
    """Revision 3 failover semantics (API changed vs rev.2 — disclosed).

    request_failover() now selects the concrete target FIRST, then checks
    that model's price via the injected lookup; approval must name the exact
    target model (approved_model_id).
    """

    def make_registry(self, price_lookup=None) -> ModelRegistry:
        reg = ModelRegistry(price_lookup=price_lookup)
        reg.add_model("conn-1", "primary")
        fb = reg.add_model("conn-1", "fallback")
        fb.is_fallback = True
        reg.set_primary("conn-1", "primary")
        return reg

    def test_unknown_price_failover_forbidden_by_default(self):
        """Unknown price is NOT free: default lookup returns None -> denied."""
        reg = self.make_registry()  # default lookup: everything unknown
        with pytest.raises(FailoverNotAllowedError):
            reg.request_failover("conn-1", "primary")

    def test_paid_failover_forbidden_without_approval(self):
        reg = self.make_registry(price_lookup=lambda cid, mid: (0.15, 0.60))
        with pytest.raises(FailoverNotAllowedError):
            reg.request_failover("conn-1", "primary")

    def test_paid_failover_with_approval_for_that_model(self):
        reg = self.make_registry(price_lookup=lambda cid, mid: (0.15, 0.60))
        entry = reg.request_failover("conn-1", "primary", approved_model_id="fallback")
        assert entry.model_id == "fallback"

    def test_approval_for_other_model_does_not_apply(self):
        """Approval must name the exact target model."""
        reg = self.make_registry(price_lookup=lambda cid, mid: (0.15, 0.60))
        with pytest.raises(FailoverNotAllowedError):
            reg.request_failover("conn-1", "primary", approved_model_id="some-other-model")

    def test_free_failover_allowed_without_approval(self):
        reg = self.make_registry(price_lookup=lambda cid, mid: (0.0, 0.0))
        entry = reg.request_failover("conn-1", "primary")
        assert entry.model_id == "fallback"

    def test_unknown_price_allowed_with_explicit_approval(self):
        reg = self.make_registry()  # unknown price
        entry = reg.request_failover("conn-1", "primary", approved_model_id="fallback")
        assert entry.model_id == "fallback"

    def test_no_fallback_configured_raises(self):
        reg = ModelRegistry()
        reg.add_model("conn-1", "only")
        with pytest.raises(RuntimeError):
            reg.request_failover("conn-1", "only")

    def test_disabled_fallback_not_used(self):
        reg = self.make_registry(price_lookup=lambda cid, mid: (0.0, 0.0))
        reg.set_enabled("conn-1", "fallback", False)
        with pytest.raises(RuntimeError):
            reg.request_failover("conn-1", "primary")

    def test_source_model_cannot_be_own_fallback(self):
        reg = ModelRegistry(price_lookup=lambda cid, mid: (0.0, 0.0))
        entry = reg.add_model("conn-1", "self-fb")
        entry.is_fallback = True
        with pytest.raises(RuntimeError):
            reg.request_failover("conn-1", "self-fb")

    def test_external_free_claim_not_trusted(self):
        """rev.2 accepted fallback_is_paid=False from the caller; rev.3 looks
        up the real price of the selected model instead."""
        reg = self.make_registry(price_lookup=lambda cid, mid: (0.15, 0.60))
        # Even if a caller wished the target were free, the lookup says paid.
        with pytest.raises(FailoverNotAllowedError):
            reg.request_failover("conn-1", "primary")

    def test_policy_object_default_denies(self):
        policy = FailoverPolicy()
        with pytest.raises(FailoverNotAllowedError):
            policy.check(target_price_known=False, target_is_paid=False, approved_for_model=False)
        with pytest.raises(FailoverNotAllowedError):
            policy.check(target_price_known=True, target_is_paid=True, approved_for_model=False)
        policy.check(target_price_known=True, target_is_paid=True, approved_for_model=True)
        policy.check(target_price_known=True, target_is_paid=False, approved_for_model=False)


# ============================================================================
# Enhanced budget mechanism
# ============================================================================

class TestEnhancedBudget:
    def test_preflight_estimates_before_send(self):
        tracker = CostTracker(budget=BudgetConfig(max_cost_usd=0.001))
        # Prices 1.0/2.0 per 1M; estimate 1000 prompt + 1000 completion = 0.003 > 0.001
        with pytest.raises(BudgetExceededError):
            tracker.preflight(1000, 1000, 1.0, 2.0)
        assert tracker.call_count == 0
        assert tracker.reserved_cost_usd == 0.0

    def test_preflight_reserves_and_record_releases(self):
        tracker = CostTracker(budget=BudgetConfig(max_cost_usd=1.0))
        # Revision 4: preflight returns a unique Reservation (identity-based,
        # exactly-once release), not a float amount.
        reservation = tracker.preflight(100, 100, 1.0, 2.0)
        assert reservation.cost_usd == pytest.approx(0.0003)
        assert tracker.reserved_cost_usd == pytest.approx(0.0003)
        from gepa_studio.types import CostState, UsageRecord
        tracker.record(UsageRecord(
            provider="p", model="m", role=None, prompt_tokens=100,
            completion_tokens=100, cost_usd=0.0003, latency_seconds=0.1,
            success=True, cost_state=CostState.CONFIRMED,
        ), reservation=reservation)
        assert tracker.reserved_cost_usd == 0.0
        assert tracker.total_cost_usd == pytest.approx(0.0003)

    def test_unknown_cost_blocked_by_default(self):
        tracker = CostTracker(budget=BudgetConfig())  # policy defaults to "block"
        with pytest.raises(UnknownCostError):
            tracker.preflight(100, 100, None, None)

    def test_unknown_cost_allow_policy(self):
        tracker = CostTracker(budget=BudgetConfig(unknown_cost_policy="allow"))
        result = tracker.preflight(100, 100, None, None)
        # Revision 4: every allowed call reserves a call slot; an unknown
        # price yields a reservation with cost_usd=None (unknown, not free).
        assert result.cost_usd is None
        assert tracker.in_flight_calls == 1

    def test_per_call_cap(self):
        tracker = CostTracker(budget=BudgetConfig(
            max_estimated_cost_per_call_usd=0.001,
        ))
        with pytest.raises(BudgetExceededError):
            tracker.preflight(10**7, 10**7, 1.0, 2.0)  # ~30 USD estimate

    def test_estimate_tokens_helper(self):
        messages = [{"role": "user", "content": "x" * 400}]
        prompt_est, completion_est = estimate_tokens(messages, 128)
        assert prompt_est >= 100  # ~400 chars / 4
        assert completion_est == 128

    def test_retry_attempts_counted(self):
        """All HTTP attempts incl. retries are metered (retries may be billed)."""
        from gepa_studio.types import UsageRecord
        tracker = CostTracker()
        tracker.record(UsageRecord(
            provider="p", model="m", role=None, prompt_tokens=10,
            completion_tokens=10, cost_usd=0.00003, latency_seconds=1.0,
            success=False, error_kind="RateLimitError", attempts=3,
        ))
        assert tracker.total_attempts == 3
        assert tracker.call_count == 1
        summary = tracker.summary()
        assert summary["http_attempts_incl_retries"] == 3

    def test_all_call_kinds_metered(self):
        """Generation, reflection, evaluation, auxiliary calls share one tracker."""
        tracker = CostTracker(budget=BudgetConfig(unknown_cost_policy="allow"))
        provider = MockProvider(tracker=tracker, budget=tracker.budget)
        provider.chat([{"role": "user", "content": "generation"}])     # task/generation
        provider.chat([{"role": "user", "content": "reflection"}])     # reflection
        provider.chat([{"role": "user", "content": "evaluation"}])      # evaluation
        provider.list_models()                                          # auxiliary
        assert tracker.call_count == 4
        kinds = [r.error_kind for r in tracker.records]
        assert all(k is None for k in kinds)

    def test_compute_cost_unknown_returns_none(self):
        assert compute_cost_usd(100, 100, None, 1.0) is None
        assert compute_cost_usd(100, 100, 1.0, None) is None
