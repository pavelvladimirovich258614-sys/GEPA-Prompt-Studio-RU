"""GEPA integration strategies: QUICK / PRO / DEEP.

Architecture-level definitions for stage 2. They encode cost controls and
 — critically — what claims each strategy is allowed to make:

- QUICK: one generation, no iterative optimization. No improvement claims.
- PRO:   several variants + evaluation + GEPA optimization of the PROMPT TEXT.
         May claim text-level improvement only if the evaluator compared
         prompt texts; may NOT claim experimental result improvement unless
         outcomes were actually generated and compared.
- DEEP:  real generation of results, multimodal analysis, feedback loop.
         The only strategy allowed to claim experimentally improved outcomes.

Video/image generation under any strategy requires explicit budget
confirmation (require_budget_confirmation=True).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional


class StrategyLevel(str, Enum):
    QUICK = "QUICK"
    PRO = "PRO"
    DEEP = "DEEP"


class EvaluationTarget(str, Enum):
    """What is actually being evaluated."""

    PROMPT_TEXT = "prompt_text"      # text-level heuristic/LLM judging of the prompt
    GENERATED_RESULT = "generated_result"  # real output of executing the prompt


@dataclass(frozen=True)
class StrategySpec:
    level: StrategyLevel
    description: str
    steps: tuple[str, ...]
    evaluation_target: EvaluationTarget
    uses_gepa_optimization: bool
    allows_improvement_claim: bool
    claim_rules: str
    require_budget_confirmation: bool
    default_max_metric_calls: Optional[int]
    default_max_cost_usd: Optional[float]


STRATEGIES: dict[StrategyLevel, StrategySpec] = {
    StrategyLevel.QUICK: StrategySpec(
        level=StrategyLevel.QUICK,
        description=(
            "Create a prompt without expensive repeated generations. "
            "Single pass through the prompt generator model."
        ),
        steps=(
            "Analyze the request.",
            "Generate one prompt via prompt_generator_model.",
            "Return the prompt with usage notes.",
        ),
        evaluation_target=EvaluationTarget.PROMPT_TEXT,
        uses_gepa_optimization=False,
        allows_improvement_claim=False,
        claim_rules="No improvement claims. The prompt is a draft, not optimized.",
        require_budget_confirmation=False,
        default_max_metric_calls=None,
        default_max_cost_usd=0.05,
    ),
    StrategyLevel.PRO: StrategySpec(
        level=StrategyLevel.PRO,
        description=(
            "Create several variants, evaluate them, and run GEPA optimization "
            "on the prompt text against a text-level evaluator."
        ),
        steps=(
            "Generate N seed variants.",
            "Evaluate prompt texts (heuristic or LLM judge).",
            "Run GEPA optimize_anything with reflection_model.",
            "Return best candidate + evaluation history.",
        ),
        evaluation_target=EvaluationTarget.PROMPT_TEXT,
        uses_gepa_optimization=True,
        allows_improvement_claim=True,
        claim_rules=(
            "May claim 'prompt text score improved on the text-level evaluator'. "
            "May NOT claim the generated result improved unless GENERATED_RESULT "
            "evaluation was actually performed."
        ),
        require_budget_confirmation=False,
        default_max_metric_calls=10,
        default_max_cost_usd=1.00,
    ),
    StrategyLevel.DEEP: StrategySpec(
        level=StrategyLevel.DEEP,
        description=(
            "Real generation of results, multimodal analysis of outputs, "
            "feedback into GEPA, and repeated optimization."
        ),
        steps=(
            "Generate seed prompt(s).",
            "Execute the prompt on the target model (real generation).",
            "Analyze the generated result (text/VLM/audio/video analysis).",
            "Feed analysis as ASI (actionable side information) to GEPA.",
            "Repeat within budget; compare original vs optimized outcomes.",
        ),
        evaluation_target=EvaluationTarget.GENERATED_RESULT,
        uses_gepa_optimization=True,
        allows_improvement_claim=True,
        claim_rules=(
            "May claim experimentally improved outcomes only when original and "
            "optimized prompts were both executed and their results compared."
        ),
        require_budget_confirmation=True,
        default_max_metric_calls=10,
        default_max_cost_usd=5.00,
    ),
}


def get_strategy(level: StrategyLevel) -> StrategySpec:
    return STRATEGIES[level]
