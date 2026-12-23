"""Seed-prompt generation (source prompts for prepared tasks).

Public API:

- PromptGenerator — generates the initial ("исходный (seed)") prompt for a
  prepared task: deterministic Russian templates by default ("template",
  a real working generator), "demo" for the demo mode, or one strict-JSON
  model call through an INJECTED provider ("provider:<label>").
- GeneratedPrompt / GeneratedPart — generation results.
- PromptNotReadyError — the task is not ready (default behavior);
  GenerationError — model generation failed.
- readiness_problems — Russian reasons why a task is not ready.

This module does NOT run GEPA and never presents its output as optimized:
the seed prompt is the INPUT of experiments (gepa_studio.experiments).
"""

from .generator import (
    GeneratedPart,
    GeneratedPrompt,
    GenerationError,
    PromptGenerator,
    PromptNotReadyError,
    readiness_problems,
)
from .templates import ASSUMPTION_MARKER, SUPPORTED_ARTIFACT_KINDS

__all__ = [
    "GeneratedPart",
    "GeneratedPrompt",
    "GenerationError",
    "PromptGenerator",
    "PromptNotReadyError",
    "readiness_problems",
    "ASSUMPTION_MARKER",
    "SUPPORTED_ARTIFACT_KINDS",
]
