"""Seed-prompt generation (source prompts for prepared tasks).

Public API:

- PromptGenerator — generates the initial ("исходный (seed)") prompt for a
  prepared task: deterministic Russian templates by default ("template",
  a real working generator), "demo" for the demo mode, or strict-JSON
  model generation through an INJECTED provider ("provider:<label>"):
  quality="pro" (default) = PICCO + Self-Discover draft + Critique & Refine
  on the same provider instance (2 calls); quality="fast" = 1 call;
  improve/ACE = always 1 call.
- GeneratedPrompt / GeneratedPart — generation results.
- PromptNotReadyError — the task is not ready (default behavior);
  GenerationError — model generation failed.
- readiness_problems — Russian reasons why a task is not ready.

This module does NOT run GEPA and never presents its output as optimized:
the seed prompt is the INPUT of experiments (gepa_studio.experiments).
"""

from .generator import (
    QUALITY_MODES,
    SECOND_PASS_FAILED_WARNING,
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
    "QUALITY_MODES",
    "SECOND_PASS_FAILED_WARNING",
    "ASSUMPTION_MARKER",
    "SUPPORTED_ARTIFACT_KINDS",
]
