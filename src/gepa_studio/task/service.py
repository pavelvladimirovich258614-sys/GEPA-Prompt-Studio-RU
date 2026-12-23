"""Unified task preparation service (Stage 3.1).

Flow: raw request -> analysis -> classification -> questions -> answers ->
updated task. The state explicitly shows whether the task still NEEDS
CLARIFICATION ("нужны уточнения") or is READY for the next substage
("готова к следующему шагу" — prompt generation and optimization are the
NEXT substage and are NOT part of this service).

Honesty and safety rules:

- The analyzer is injected; by default it is the rule-based analyzer, and
  the state records the analysis kind ("rule" or "provider:<label>"). No
  provider is ever constructed here — no hidden cloud calls. Tests inject
  fakes; a real provider (with its budgets) is passed by the caller.
- A failed or malformed model analysis does not crash the service: the
  state becomes ANALYSIS_FAILED with a Russian error description, the raw
  request is preserved and nothing is invented.
- Model-extracted values are stored as labeled ASSUMPTIONS (never as user
  facts) until the user confirms them in an answer.
- Answering is strict: only currently open questions, no double answers,
  unknown question ids are rejected.
"""

from __future__ import annotations

import re
import threading
import uuid
from dataclasses import dataclass, field as dc_field
from typing import Optional

from .spec import TaskField, TaskSpec, TaskSpecError
from .intent import (
    AnalysisError,
    Extracted,
    IntentAnalysis,
    RuleIntentAnalyzer,
    TaskAnalyzer,
)
from .classify import (
    TaskClassification,
    RuleTaskClassifier,
    resolve_ambiguity,
    reclassify_from_answer,
)
from .clarify import (
    CATEGORY_FIELD,
    ClarificationEngine,
    ClarificationQuestion,
    is_decline,
)
from ..errors import ProviderError


class TaskPreparationStatus:
    """Explicit preparation states (string values are user-visible)."""

    #: The analyzer failed (malformed model answer, provider error...).
    ANALYSIS_FAILED = "analysis_failed"
    #: «Нужны уточнения» — open required questions exist.
    NEEDS_CLARIFICATION = "needs_clarification"
    #: «Готова к следующему шагу» — no open required questions.
    READY = "ready"


@dataclass
class TaskPreparationState:
    """Everything the caller (future UI) needs about one prepared task."""

    task_id: str
    status: str
    spec: TaskSpec
    classification: Optional[TaskClassification]
    questions: tuple[ClarificationQuestion, ...]
    answered_question_ids: tuple[str, ...]
    declined_fields: tuple[str, ...]
    analysis_kind: str
    status_note: str = ""
    analysis_error: Optional[str] = None

    @property
    def needs_clarification(self) -> bool:
        return self.status == TaskPreparationStatus.NEEDS_CLARIFICATION

    @property
    def ready(self) -> bool:
        return self.status == TaskPreparationStatus.READY


@dataclass
class _Session:
    spec: TaskSpec
    classification: Optional[TaskClassification]
    analysis_kind: str
    analysis_error: Optional[str] = None
    answered_question_ids: set[str] = dc_field(default_factory=set)
    question_by_id: dict[str, ClarificationQuestion] = dc_field(default_factory=dict)


def _merge_analysis(
    spec: TaskSpec, analysis: IntentAnalysis, analyzer_kind: str
) -> None:
    """Merge analyzer output into the spec with honest provenance.

    Values extracted from the user's own text (rule analyzer, with evidence)
    become USER FACTS (origin="request"). Values produced by a model
    analyzer become LABELED ASSUMPTIONS. Anything of the wrong shape raises
    AnalysisError — a malformed analysis must not silently build a spec.
    """
    single_values = (
        (TaskField.GOAL, analysis.goal),
        (TaskField.AUDIENCE, analysis.audience),
        (TaskField.OUTPUT_FORMAT, analysis.output_format),
        (TaskField.OUTPUT_LANGUAGE, analysis.output_language),
        (TaskField.TARGET_MODEL, analysis.target_model),
    )
    multi_values = (
        (TaskField.SOURCE_DATA, analysis.source_data),
        (TaskField.CONSTRAINTS, analysis.constraints),
        (TaskField.EVALUATION_CRITERIA, analysis.evaluation_criteria),
    )
    for field, extracted in single_values:
        if extracted is None:
            continue
        if not isinstance(extracted, Extracted):
            raise AnalysisError(
                f"Анализатор вернул некорректные данные для поля '{field.value}'"
            )
        if extracted.from_user_text:
            spec.set_user_fact(
                field, extracted.value, origin="request", evidence=extracted.evidence
            )
        else:
            spec.add_assumption(
                field, extracted.value, inferred_by=analyzer_kind,
                reason="значение предложено модельным анализатором; подтвердите",
            )
    for field, extracted_list in multi_values:
        if not extracted_list:
            continue
        if not all(isinstance(e, Extracted) for e in extracted_list):
            raise AnalysisError(
                f"Анализатор вернул некорректные данные для поля '{field.value}'"
            )
        from_user = [e for e in extracted_list if e.from_user_text]
        by_model = [e for e in extracted_list if not e.from_user_text]
        if from_user:
            spec.set_user_fact(
                field, tuple(e.value for e in from_user),
                origin="request", evidence="; ".join(e.evidence for e in from_user),
            )
        if by_model:
            spec.add_assumption(
                field, tuple(e.value for e in by_model), inferred_by=analyzer_kind,
                reason="значения предложены модельным анализатором; подтвердите",
            )
    for assumption in analysis.assumptions:
        spec.add_assumption(
            assumption.field, assumption.value,
            inferred_by=assumption.inferred_by or analyzer_kind,
            reason=assumption.reason,
        )


class TaskPreparationService:
    """request -> analysis -> classification -> questions -> answers -> task."""

    def __init__(
        self,
        *,
        analyzer: Optional[TaskAnalyzer] = None,
        classifier=None,
        max_questions: int = 8,
    ):
        self.analyzer = analyzer if analyzer is not None else RuleIntentAnalyzer()
        self.classifier = classifier if classifier is not None else RuleTaskClassifier()
        self.max_questions = max_questions
        self._clarifier = ClarificationEngine()
        self._sessions: dict[str, _Session] = {}
        self._lock = threading.Lock()

    # -- public API ---------------------------------------------------------

    def submit(self, raw_request: str) -> TaskPreparationState:
        """Start preparing a new task from a raw request."""
        if not isinstance(raw_request, str) or not raw_request.strip():
            raise TaskSpecError("raw_request must be a non-empty string")
        task_id = uuid.uuid4().hex[:12]
        spec = TaskSpec(raw_request=raw_request)
        analysis_kind = getattr(self.analyzer, "kind", "unknown")
        try:
            analysis = self.analyzer.analyze(raw_request)
            if not isinstance(analysis, IntentAnalysis):
                raise AnalysisError(
                    "Анализатор вернул данные неподдерживаемого типа"
                )
            _merge_analysis(spec, analysis, analysis_kind)
        except (AnalysisError, ProviderError) as exc:
            session = _Session(
                spec=spec, classification=None, analysis_kind=analysis_kind,
                analysis_error=str(exc),
            )
            state = TaskPreparationState(
                task_id=task_id,
                status=TaskPreparationStatus.ANALYSIS_FAILED,
                spec=spec,
                classification=None,
                questions=(),
                answered_question_ids=(),
                declined_fields=(),
                analysis_kind=analysis_kind,
                analysis_error=str(exc),
                status_note="Анализ не удался: " + str(exc),
            )
            with self._lock:
                self._sessions[task_id] = session
            return state

        classification = self.classifier.classify(raw_request)
        session = _Session(
            spec=spec, classification=classification, analysis_kind=analysis_kind
        )
        with self._lock:
            self._sessions[task_id] = session
        return self._rebuild(task_id, session)

    def answer(
        self, task_id: str, answers: dict[str, Optional[str]]
    ) -> TaskPreparationState:
        """Apply user answers to open questions; return the updated state.

        Values become USER FACTS (origin="answer"). None / "не знаю" /
        "пропустить" records the field as explicitly declined — it is never
        asked again and never invented.
        """
        if not isinstance(answers, dict):
            raise ValueError("answers must be a dict of question_id -> value")
        with self._lock:
            session = self._sessions.get(task_id)
            if session is None:
                raise KeyError(f"Unknown task_id: {task_id!r}")
            for question_id, answer in answers.items():
                self._apply_one(session, question_id, answer)
            state = self._rebuild(task_id, session)
        return state

    def get(self, task_id: str) -> TaskPreparationState:
        """Return the current state of a task."""
        with self._lock:
            session = self._sessions.get(task_id)
            if session is None:
                raise KeyError(f"Unknown task_id: {task_id!r}")
            return self._rebuild(task_id, session)

    # -- internals ----------------------------------------------------------

    def _apply_one(self, session: _Session, question_id: str, answer) -> None:
        question = session.question_by_id.get(question_id)
        if question is None:
            raise ValueError(
                f"Question {question_id!r} is not currently open for this task"
            )
        if question_id in session.answered_question_ids:
            raise ValueError(f"Question {question_id!r} is already answered")

        if question.field == CATEGORY_FIELD:
            session.answered_question_ids.add(question_id)
            self._apply_category_answer(session, question, answer)
            return

        field = TaskField(question.field)
        session.answered_question_ids.add(question_id)
        if is_decline(answer):
            # Explicit skip / "не знаю": recorded, never asked again, never
            # invented. A required field declined by the user stops blocking.
            session.spec.declare_declined(field)
            return
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError(f"Invalid answer for {question_id!r}")
        session.spec.set_user_fact(
            field, answer, origin="answer",
            evidence=f"ответ пользователя: {answer}",
        )

    def _apply_category_answer(
        self, session: _Session, question: ClarificationQuestion, answer
    ) -> None:
        if question.options:
            # Ambiguity resolution: choose one or several candidate ids.
            if not isinstance(answer, str) or not answer.strip():
                raise ValueError("Category answer must be a non-empty string")
            chosen = [part.strip() for part in re.split(r"[,;+]", answer) if part.strip()]
            session.classification = resolve_ambiguity(
                session.classification, chosen, by="answer"
            )
            return
        # Unknown category: free text -> re-classify against the catalog.
        classification = reclassify_from_answer(
            answer, analyzer_kind=session.analysis_kind
        )
        if classification is not None:
            session.classification = classification
        # Still unrecognizable: category stays unknown; the question is
        # marked answered so it is not repeated.

    def _rebuild(self, task_id: str, session: _Session) -> TaskPreparationState:
        """Recompute questions and the explicit status from current data."""
        if session.classification is None:
            # Analysis failed state: nothing to clarify yet.
            session.question_by_id = {}
            return TaskPreparationState(
                task_id=task_id,
                status=TaskPreparationStatus.ANALYSIS_FAILED,
                spec=session.spec,
                classification=None,
                questions=(),
                answered_question_ids=tuple(sorted(session.answered_question_ids)),
                declined_fields=tuple(sorted(
                    f.value for f in session.spec.declined_fields
                )),
                analysis_kind=session.analysis_kind,
                analysis_error=session.analysis_error,
                status_note=("Анализ не удался: " + session.analysis_error)
                if session.analysis_error else "Анализ не удался.",
            )

        questions = self._clarifier.build_questions(
            session.spec,
            session.classification,
            answered_question_ids=frozenset(session.answered_question_ids),
            max_questions=self.max_questions,
        )
        session.question_by_id = {q.question_id: q for q in questions}
        open_required = [q for q in questions if q.required]
        if open_required:
            status = TaskPreparationStatus.NEEDS_CLARIFICATION
            note = "Нужны уточнения: ответьте на обязательные вопросы."
        else:
            status = TaskPreparationStatus.READY
            declined_required = [
                f for f in session.classification.required_fields
                if session.spec.is_declined(f)
            ]
            note = "Готова к следующему шагу (генерация промптов — следующий подэтап)."
            if declined_required:
                names = ", ".join(f.value for f in declined_required)
                note += f" Пропущено пользователем: {names}."
            if session.classification.primary == "unknown":
                note += " Категория задачи осталась неопределённой."
        return TaskPreparationState(
            task_id=task_id,
            status=status,
            spec=session.spec,
            classification=session.classification,
            questions=questions,
            answered_question_ids=tuple(sorted(session.answered_question_ids)),
            declined_fields=tuple(sorted(
                f.value for f in session.spec.declined_fields
            )),
            analysis_kind=session.analysis_kind,
            status_note=note,
        )
