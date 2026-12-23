"""Stage 3.1: task preparation and clarification (programmatic service).

Public API:

- TaskSpec / TaskField — typed task description; user facts, labeled
  assumptions and declined fields are stored separately.
- RuleIntentAnalyzer / ProviderTaskAnalyzer / TaskAnalyzer / IntentAnalysis —
  intent analysis (rule-based by default; a provider-backed analyzer is
  injected by the caller, never constructed here).
- RuleTaskClassifier / CATEGORY_CATALOG / TaskClassification — classification
  over the project category catalog, with multi-label, ambiguous and unknown
  outcomes.
- ClarificationEngine / ClarificationQuestion — non-repeating required and
  optional questions; decline ("не знаю") is recorded, never invented.
- TaskPreparationService / TaskPreparationState — the unified flow:
  request -> analysis -> classification -> questions -> answers -> updated
  task, with explicit status ("needs_clarification" / "ready" /
  "analysis_failed").

Prompt generation and optimization are the NEXT substage and are NOT here.
"""

from .spec import (
    FIELD_TITLES_RU,
    MULTI_VALUE_FIELDS,
    Assumption,
    TaskField,
    TaskSpec,
    TaskSpecError,
    UserFact,
)
from .intent import (
    AnalysisError,
    Extracted,
    IntentAnalysis,
    ProviderTaskAnalyzer,
    RuleIntentAnalyzer,
    TaskAnalyzer,
)
from .classify import (
    AMBIGUITY_EPSILON,
    ARTIFACT_KINDS,
    CATEGORY_BY_ID,
    CATEGORY_CATALOG,
    CategoryDef,
    CategoryScore,
    LOW_CONFIDENCE_SCORE,
    MULTI_LABEL_RATIO,
    UNKNOWN_CATEGORY,
    RuleTaskClassifier,
    TaskClassification,
    resolve_ambiguity,
)
from .clarify import (
    CATEGORY_FIELD,
    DECLINE_MARKERS,
    ClarificationEngine,
    ClarificationQuestion,
    is_decline,
)
from .service import (
    TaskPreparationError,
    TaskPreparationService,
    TaskPreparationState,
    TaskPreparationStatus,
)

__all__ = [
    # spec
    "FIELD_TITLES_RU", "MULTI_VALUE_FIELDS", "Assumption", "TaskField",
    "TaskSpec", "TaskSpecError", "UserFact",
    # intent
    "AnalysisError", "Extracted", "IntentAnalysis", "ProviderTaskAnalyzer",
    "RuleIntentAnalyzer", "TaskAnalyzer",
    # classify
    "AMBIGUITY_EPSILON", "ARTIFACT_KINDS", "CATEGORY_BY_ID", "CATEGORY_CATALOG",
    "CategoryDef", "CategoryScore", "LOW_CONFIDENCE_SCORE", "MULTI_LABEL_RATIO",
    "UNKNOWN_CATEGORY", "RuleTaskClassifier", "TaskClassification",
    "resolve_ambiguity",
    # clarify
    "CATEGORY_FIELD", "DECLINE_MARKERS", "ClarificationEngine",
    "ClarificationQuestion", "is_decline",
    # service
    "TaskPreparationError", "TaskPreparationService", "TaskPreparationState", "TaskPreparationStatus",
]
