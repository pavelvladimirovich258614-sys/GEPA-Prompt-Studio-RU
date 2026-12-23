"""Unified task preparation service (Stage 3.1).

Flow: raw request -> analysis -> classification -> questions -> answers ->
updated task. The state explicitly shows whether the task still NEEDS
CLARIFICATION ("нужны уточнения"), is READY for the next substage ("готова
к следующему шагу" — prompt generation and optimization are the NEXT
substage and are NOT part of this service), or is explicitly INCOMPLETE.

Readiness semantics (revision 1 — documented contract):

- A required field is satisfied ONLY by a USER FACT (from the request or
  from an answer). An analyzer ASSUMPTION on a required field blocks until
  the user confirms or corrects it.
- Declining a required question ("не знаю" / None / "пропустить") NEVER
  makes the task ready: the declined field becomes an explicit blocker,
  the question is not repeated, and the state reports incompleteness
  (status `incomplete` with a blockers list).
- Readiness is computed over the WHOLE specification (all required fields
  of the selected categories + category resolution), never from the shown
  portion of questions; max_questions limits what is DISPLAYED, not what
  is REQUIRED. A task is never declared ready without a user-confirmed
  goal.
- Optional assumptions may stay labeled and never block.

Answer application (revision 1 — validate first, then apply):

- The WHOLE answer package is validated before any change: only currently
  open questions, no double answers, valid value shapes, valid category
  choices. On any error the session stays exactly as it was and the
  caller may retry with corrected answers.
- A successfully accepted answer is final: answering the same question
  again is rejected (explicit contract).
- Values become USER FACTS (origin="answer"); declined fields are recorded
  and never invented.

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
"""

from __future__ import annotations

import re
import threading
import uuid
from dataclasses import dataclass, field as dc_field
from typing import Optional

from .spec import TaskField, TaskSpec, TaskSpecError, clean_field_value
from .intent import (
    AnalysisError,
    Extracted,
    IntentAnalysis,
    RuleIntentAnalyzer,
    TaskAnalyzer,
)
from .classify import (
    UNKNOWN_CATEGORY,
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
    """Explicit preparation states (string values are user-visible).

    analysis_failed      — the analyzer failed (malformed model answer,
                           provider error...).
    needs_clarification  — «нужны уточнения»: open required questions exist
                           (some may be beyond the shown portion).
    incomplete           — «недостаточно данных»: the user declined required
                           questions (or the category stayed unresolved), no
                           questions remain to ask; the task is explicitly
                           NOT ready and blockers are listed.
    ready                — «готова к следующему шагу»: every required field
                           holds a USER FACT and the category is resolved.
    """

    ANALYSIS_FAILED = "analysis_failed"
    NEEDS_CLARIFICATION = "needs_clarification"
    INCOMPLETE = "incomplete"
    READY = "ready"


@dataclass(frozen=True)
class PreparationBlocker:
    """One explicit reason why the task is not ready.

    askable: True when a question about this blocker can still be asked
    (the status is then needs_clarification); False for declined or
    unresolved-without-questions blockers (the status is then incomplete).
    """

    kind: str        # "missing" | "unconfirmed_assumption" | "declined" | "category"
    field: str       # TaskField value or "category"
    description: str  # Russian, user-facing
    askable: bool = True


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
    blockers: tuple[PreparationBlocker, ...] = ()
    status_note: str = ""
    analysis_error: Optional[str] = None

    @property
    def needs_clarification(self) -> bool:
        return self.status == TaskPreparationStatus.NEEDS_CLARIFICATION

    @property
    def ready(self) -> bool:
        return self.status == TaskPreparationStatus.READY

    @property
    def incomplete(self) -> bool:
        return self.status == TaskPreparationStatus.INCOMPLETE


@dataclass
class _Session:
    spec: TaskSpec
    classification: Optional[TaskClassification]
    analysis_kind: str
    analysis_error: Optional[str] = None
    category_declined: bool = False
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

        Revision 1: the whole package is validated BEFORE any change — on
        error the session stays exactly as it was and nothing is applied
        (no partial application, no question marked answered by an invalid
        value). Values become USER FACTS; None / "не знаю" / "пропустить"
        records the field as explicitly declined — never asked again, never
        invented, and (for required fields) keeps the task explicitly
        incomplete instead of ready.
        """
        if not isinstance(answers, dict):
            raise ValueError("answers must be a dict of question_id -> value")
        with self._lock:
            session = self._sessions.get(task_id)
            if session is None:
                raise KeyError(f"Unknown task_id: {task_id!r}")
            plans = self._validate_package(session, answers)
            for question, answer in plans:
                self._apply_one(session, question, answer)
            state = self._rebuild(task_id, session)
        return state

    def get(self, task_id: str) -> TaskPreparationState:
        """Return the current state of a task."""
        with self._lock:
            session = self._sessions.get(task_id)
            if session is None:
                raise KeyError(f"Unknown task_id: {task_id!r}")
            return self._rebuild(task_id, session)

    # -- validation (no mutation) -------------------------------------------

    def _validate_package(
        self, session: _Session, answers: dict
    ) -> list[tuple[ClarificationQuestion, object]]:
        """Validate every answer; raise before ANY session change."""
        plans: list[tuple[ClarificationQuestion, object]] = []
        for question_id, answer in answers.items():
            question = session.question_by_id.get(question_id)
            if question is None:
                raise ValueError(
                    f"Question {question_id!r} is not currently open for this task"
                )
            if question_id in session.answered_question_ids:
                raise ValueError(f"Question {question_id!r} is already answered")
            if question.field == CATEGORY_FIELD:
                self._validate_category_answer(session, question, answer)
            else:
                field = TaskField(question.field)
                if not is_decline(answer):
                    if not isinstance(answer, str) or not answer.strip():
                        raise ValueError(f"Invalid answer for {question_id!r}")
                    # Validate the future fact value without mutating the
                    # spec (TaskSpecError is a ValueError subclass).
                    clean_field_value(answer, field)
            plans.append((question, answer))
        return plans

    @staticmethod
    def _validate_category_answer(
        session: _Session, question: ClarificationQuestion, answer
    ) -> None:
        if is_decline(answer):
            return  # explicit decline of the category question is allowed
        if not isinstance(answer, str) or not answer.strip():
            raise ValueError("Category answer must be a non-empty string")
        if question.options:
            chosen = [p.strip() for p in re.split(r"[,;+]", answer) if p.strip()]
            if not chosen:
                raise ValueError("Category answer must name at least one option")
            candidates = set(session.classification.ambiguity_between) or {
                session.classification.primary
            }
            unknown = [c for c in chosen if c not in candidates]
            if unknown:
                raise ValueError(
                    f"Category is not among the candidates: {unknown!r}"
                )

    # -- application (mutation only after full validation) -------------------

    def _apply_one(self, session: _Session, question: ClarificationQuestion, answer) -> None:
        session.answered_question_ids.add(question.question_id)

        if question.field == CATEGORY_FIELD:
            if is_decline(answer):
                # Explicit refusal to pick a category: recorded, never asked
                # again, and the task stays explicitly incomplete.
                session.category_declined = True
                return
            if question.options:
                chosen = [p.strip() for p in re.split(r"[,;+]", answer) if p.strip()]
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
            # marked answered so it is not repeated (blocker remains).
            return

        field = TaskField(question.field)
        if is_decline(answer):
            # Explicit skip / "не знаю": recorded, never asked again, never
            # invented. The task becomes explicitly incomplete, not ready.
            session.spec.declare_declined(field)
            return
        session.spec.set_user_fact(
            field, answer, origin="answer",
            evidence=f"ответ пользователя: {answer}",
        )

    # -- state computation ----------------------------------------------------

    @staticmethod
    def _compute_blockers(session: _Session) -> tuple[PreparationBlocker, ...]:
        """All reasons the task is not ready, over the WHOLE spec.

        Not limited to the shown portion of questions: a required field
        beyond max_questions is still a blocker (max_questions limits the
        display, never the requirements).
        """
        classification = session.classification
        spec = session.spec
        blockers: list[PreparationBlocker] = []

        # Category blocker: the category must be resolved (neither ambiguous
        # nor unknown) for the task to be ready.
        if classification.is_ambiguous or classification.primary == UNKNOWN_CATEGORY:
            if "q:category" in session.answered_question_ids:
                if session.category_declined:
                    blockers.append(PreparationBlocker(
                        kind="declined", field="category",
                        description="категория задачи отклонена пользователем",
                        askable=False,
                    ))
                else:
                    # Answered, but the answer did not resolve the category.
                    blockers.append(PreparationBlocker(
                        kind="category", field="category",
                        description="категория задачи не определена",
                        askable=False,
                    ))
            else:
                blockers.append(PreparationBlocker(
                    kind="category", field="category",
                    description="категория задачи не определена",
                    askable=True,
                ))

        for field in classification.required_fields:
            title = field.value
            if spec.is_user_confirmed(field):
                continue
            if spec.is_declined(field):
                blockers.append(PreparationBlocker(
                    kind="declined", field=title,
                    description=f"отклонено пользователем: {title}",
                    askable=False,
                ))
            elif spec.has_value(field):
                blockers.append(PreparationBlocker(
                    kind="unconfirmed_assumption", field=title,
                    description=f"требует подтверждения (предположение анализатора): {title}",
                    askable=True,
                ))
            else:
                blockers.append(PreparationBlocker(
                    kind="missing", field=title,
                    description=f"не указано: {title}",
                    askable=True,
                ))
        return tuple(blockers)

    def _rebuild(self, task_id: str, session: _Session) -> TaskPreparationState:
        """Recompute questions, blockers and the explicit status."""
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
                blockers=(),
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

        blockers = self._compute_blockers(session)
        askable = any(b.askable for b in blockers)
        if not blockers:
            status = TaskPreparationStatus.READY
            note = "Готова к следующему шагу (генерация промптов — следующий подэтап)."
        elif askable:
            status = TaskPreparationStatus.NEEDS_CLARIFICATION
            note = "Нужны уточнения: ответьте на обязательные вопросы."
            declined = [b.description for b in blockers if b.kind == "declined"]
            if declined:
                note += " Отклонено пользователем: " + ", ".join(declined) + "."
        else:
            # Nothing left to ask, but required information is missing:
            # explicit incompleteness, never "ready".
            status = TaskPreparationStatus.INCOMPLETE
            note = ("Недостаточно данных: обязательные сведения не получены. "
                    "Задача не готова к следующему шагу. Препятствия: "
                    + "; ".join(b.description for b in blockers) + ".")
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
            blockers=blockers,
            status_note=note,
        )
