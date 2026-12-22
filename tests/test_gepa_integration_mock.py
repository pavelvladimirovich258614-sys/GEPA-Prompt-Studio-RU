"""End-to-end autonomous GEPA optimization through the Provider Manager bridge.

Proves — without any paid API calls — that:
1. GEPA 0.1.4 optimize_anything runs with OUR provider layer as reflection_lm.
2. GEPA actually proposes and evaluates NEW candidates (not just the seed).
3. Usage metering and budgets of the Provider Manager apply to GEPA runs.

The reflection model is a deterministic mock that returns a fixed improved
candidate; the evaluator scores keyword presence. This tests the integration
mechanism, not prompt quality.
"""

from __future__ import annotations

import pytest

from gepa.optimize_anything import (
    EngineConfig,
    GEPAConfig,
    ReflectionConfig,
    optimize_anything,
)
from gepa_studio.gepa_bridge import GepaReflectionLM
from gepa_studio.providers.mock import MockProvider
from gepa_studio.types import BudgetConfig

KEYWORDS = ["helpful", "assistant", "concise", "clear"]
IMPROVED_CANDIDATE = "You are a helpful assistant. Be concise and clear."


def keyword_evaluator(candidate) -> tuple[float, dict]:
    text = candidate if isinstance(candidate, str) else str(candidate)
    score = sum(1 for kw in KEYWORDS if kw in text.lower()) / len(KEYWORDS)
    return score, {"Feedback": f"keyword coverage: {score}"}


class FixedImprovingMock(MockProvider):
    """Reflection-model double that always proposes the same improved text."""

    def _respond(self, messages):
        self.calls.append(list(messages))
        self._maybe_fail()
        self._record_usage(
            model=self.model, prompt_tokens=50, completion_tokens=20,
            latency=0.001, success=True,
        )
        return IMPROVED_CANDIDATE


def run_gepa(provider: MockProvider, max_metric_calls: int = 6):
    config = GEPAConfig(
        engine=EngineConfig(
            max_metric_calls=max_metric_calls,
            raise_on_exception=True,
            display_progress_bar=False,
            seed=42,
        ),
        reflection=ReflectionConfig(reflection_lm=GepaReflectionLM(provider)),
    )
    return optimize_anything(
        seed_candidate="You are a helper.",
        evaluator=keyword_evaluator,
        objective="Maximize presence of keywords: helpful, assistant, concise, clear.",
        config=config,
    )


class TestGepaEndToEndMock:
    def test_gepa_proposes_new_candidate_and_improves_score(self):
        provider = FixedImprovingMock(budget=BudgetConfig(max_calls=500))
        result = run_gepa(provider)

        # GEPA explored more than just the seed
        assert len(result.candidates) >= 2
        # The improved candidate was actually evaluated and won
        assert result.best_candidate == IMPROVED_CANDIDATE
        best_score = result.val_aggregate_scores[result.best_idx]
        seed_score = result.val_aggregate_scores[0]
        assert best_score > seed_score
        assert best_score == pytest.approx(1.0)
        # Our provider layer metered the reflection calls
        assert provider.tracker.call_count >= 1
        assert provider.tracker.total_cost_usd is not None

    def test_gepa_run_respects_provider_budget(self):
        """Provider budget stops spending during a GEPA run.

        Verified behavior of GEPA 0.1.4: it CATCHES reflection-LM errors and
        continues the loop without new proposals ('Reflective mutation did not
        propose a new candidate'). Therefore BudgetExceededError does not
        propagate — but the budget holds: no further provider calls are made.
        """
        provider = FixedImprovingMock(budget=BudgetConfig(max_calls=1))
        result = run_gepa(provider, max_metric_calls=10)

        # Spending stopped: exactly one metered provider call despite GEPA
        # attempting further reflections.
        assert provider.tracker.call_count == 1
        # The one successful reflection still produced an accepted candidate.
        assert len(result.candidates) >= 2
        assert result.best_candidate == IMPROVED_CANDIDATE

    def test_result_serialization_roundtrip(self):
        """GEPAResult.to_dict/from_dict work for runs through our bridge."""
        from gepa import GEPAResult

        provider = FixedImprovingMock(budget=BudgetConfig(max_calls=500))
        result = run_gepa(provider)
        data = result.to_dict()
        restored = GEPAResult.from_dict(data)
        assert restored.best_candidate == result.best_candidate
        assert restored.val_aggregate_scores == result.val_aggregate_scores
