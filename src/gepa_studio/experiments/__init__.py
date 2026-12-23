"""Experiment modes (QUICK / PRO / DEEP) and evaluation on real GEPA 0.1.4.

Public API:

- ExperimentRunner / RunResult / CandidateRecord / RunStatus — one run of a
  prepared task with a seed prompt: QUICK (draft, no evaluation), PRO (real
  gepa.optimize_anything over a deterministic prompt-TEXT evaluator), DEEP
  (execution of seed vs optimized prompts on the same examples, evaluation
  of answers, feedback into GEPA, honest comparison).
- RunStopped — the stop signal raised inside evaluators (must escape
  optimize_anything); the runner maps it to STOPPED_BY_USER.
- MissingProviderRoleError — an honest error for a missing provider role.
- Criteria helpers (criteria.py): explicit criteria lists with
  "deterministic" and "model" kinds, identical for seed and candidates.

Honesty: PRO may only claim a change of the prompt-TEXT score; only DEEP
executes prompts and may report an experimentally observed (non-)improvement.
Image/video/audio categories are refused with UNSUPPORTED and zero calls.
"""

from .criteria import (
    Criterion,
    build_deep_criteria,
    build_text_criteria,
)
from .evaluators import (
    DeepEvaluator,
    EvaluationSink,
    JudgeResult,
    RunStopped,
    TextEvaluator,
)
from .runner import (
    CandidateRecord,
    ExperimentRunner,
    MissingProviderRoleError,
    RunResult,
    RunStatus,
)

__all__ = [
    "Criterion",
    "build_deep_criteria",
    "build_text_criteria",
    "DeepEvaluator",
    "EvaluationSink",
    "JudgeResult",
    "RunStopped",
    "TextEvaluator",
    "CandidateRecord",
    "ExperimentRunner",
    "MissingProviderRoleError",
    "RunResult",
    "RunStatus",
]
