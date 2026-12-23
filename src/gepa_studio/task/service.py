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

import json
import re
import threading
import uuid
from dataclasses import dataclass, field as dc_field
from typing import Optional

from .spec import (
    MULTI_VALUE_FIELDS,
    TaskField,
    TaskSpec,
    TaskSpecError,
    clean_field_value,
)
from .intent import (
    AnalysisError,
    Extracted,
    IntentAnalysis,
    RuleIntentAnalyzer,
    TaskAnalyzer,
)
from .classify import (
    UNKNOWN_CATEGORY,
    CategoryScore,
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


class TaskPreparationError(ValueError):
    """Invalid preparation data (e.g. a damaged session snapshot).

    A ValueError subclass carrying a RUSSIAN, user-facing message: callers
    (API endpoints) may show it as-is. Restoration NEVER turns damaged
    data into an empty task — the error is the outcome.
    """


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


# ---------------------------------------------------------------------------
# Session snapshots (workstream A, task A1): export / restore
# ---------------------------------------------------------------------------

#: Current snapshot format version (schema_version field of the snapshot).
SESSION_SNAPSHOT_VERSION = 1

#: Allowed keys of a session snapshot (strict validation: unknown or
#: missing keys mean DAMAGED data, never a silently emptied task).
_SNAPSHOT_TOP_KEYS = frozenset({
    "schema_version", "task_id", "raw_request", "analysis_kind",
    "analysis_error", "category_declined", "answered_question_ids",
    "spec", "classification",
})
_SNAPSHOT_SPEC_KEYS = frozenset({"user_facts", "assumptions", "declined", "values"})
_USER_FACT_KEYS = frozenset({"field", "value", "origin", "evidence"})
_ASSUMPTION_KEYS = frozenset({"field", "value", "inferred_by", "reason"})
_CLASSIFICATION_KEYS = frozenset({
    "primary", "selected", "scores", "artifacts", "is_ambiguous",
    "ambiguity_between", "confidence", "analyzer_kind", "category_resolved_by",
})
_SCORE_KEYS = frozenset({"category_id", "score"})


def _damaged(reason: str) -> TaskPreparationError:
    """The single error factory for damaged session snapshots (RU message)."""
    return TaskPreparationError(f"Снимок сессии повреждён: {reason}")


def _require_dict(value, what: str) -> dict:
    if not isinstance(value, dict):
        raise _damaged(f"{what} должен быть JSON-объектом")
    return value


def _check_unknown_keys(block: dict, allowed: frozenset, what: str) -> None:
    unknown = sorted(str(key) for key in block if key not in allowed)
    if unknown:
        raise _damaged(f"неизвестные поля в {what}: {', '.join(unknown)}")


def _check_missing_keys(block: dict, required: frozenset, what: str) -> None:
    missing = sorted(required - set(block))
    if missing:
        raise _damaged(f"отсутствуют поля {what}: {', '.join(missing)}")


def _parse_field_name(raw) -> TaskField:
    try:
        return TaskField(raw)
    except ValueError:
        raise _damaged(f"неизвестное поле задачи: {raw!r}") from None


def _parse_snapshot_value(raw, field_name: str):
    """Validate/normalize a field value of the snapshot WITHOUT inventing.

    Strings and lists of strings only (multi-value fields are lists in
    JSON); the value is cleaned exactly as live answers are (clean_field_value).
    """
    if isinstance(raw, str):
        candidate = raw
    elif isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        candidate = tuple(raw)
    else:
        raise _damaged(f"некорректное значение поля {field_name}")
    try:
        return clean_field_value(candidate, TaskField(field_name))
    except TaskSpecError as exc:
        raise _damaged(f"некорректное значение поля {field_name}: {exc}") from None


def _parse_classification_block(block) -> TaskClassification:
    block = _require_dict(block, "блок classification")
    _check_unknown_keys(block, _CLASSIFICATION_KEYS, "classification")
    _check_missing_keys(block, _CLASSIFICATION_KEYS, "classification")
    primary = block["primary"]
    if not isinstance(primary, str) or not primary.strip():
        raise _damaged("некорректный primary в classification")
    for list_key in ("selected", "ambiguity_between", "artifacts"):
        value = block[list_key]
        if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() for item in value
        ):
            raise _damaged(f"некорректный {list_key} в classification")
    scores_raw = block["scores"]
    if not isinstance(scores_raw, list):
        raise _damaged("некорректный блок scores в classification")
    scores: list[CategoryScore] = []
    for item in scores_raw:
        item = _require_dict(item, "элемент scores")
        _check_unknown_keys(item, _SCORE_KEYS, "scores")
        _check_missing_keys(item, _SCORE_KEYS, "scores")
        category_id = item["category_id"]
        if not isinstance(category_id, str) or not category_id.strip():
            raise _damaged("некорректный category_id в scores")
        score = item["score"]
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise _damaged("некорректный score в classification")
        scores.append(CategoryScore(category_id, float(score)))
    is_ambiguous = block["is_ambiguous"]
    if not isinstance(is_ambiguous, bool):
        raise _damaged("некорректный is_ambiguous в classification")
    confidence = block["confidence"]
    if not isinstance(confidence, str) or not confidence.strip():
        raise _damaged("некорректный confidence в classification")
    analyzer_kind = block["analyzer_kind"]
    if not isinstance(analyzer_kind, str) or not analyzer_kind.strip():
        raise _damaged("некорректный analyzer_kind в classification")
    category_resolved_by = block["category_resolved_by"]
    if not isinstance(category_resolved_by, str):
        raise _damaged("некорректный category_resolved_by в classification")
    return TaskClassification(
        primary=primary,
        scores=tuple(scores),
        selected=tuple(block["selected"]),
        artifacts=tuple(block["artifacts"]),
        is_ambiguous=is_ambiguous,
        ambiguity_between=tuple(block["ambiguity_between"]),
        confidence=confidence,
        analyzer_kind=analyzer_kind,
        category_resolved_by=category_resolved_by,
    )


def _json_value(value) -> object:
    """TaskField value -> JSON-safe: str stays str, tuple -> list."""
    if value is None:
        return None
    if isinstance(value, tuple):
        return [str(item) for item in value]
    return str(value)


def _classification_snapshot(
    classification: Optional[TaskClassification],
) -> Optional[dict]:
    """Full classification view for the snapshot (scores included)."""
    if classification is None:
        return None
    return {
        "primary": classification.primary,
        "selected": list(classification.selected),
        "scores": [
            {"category_id": score.category_id, "score": score.score}
            for score in classification.scores
        ],
        "artifacts": list(classification.artifacts),
        "is_ambiguous": classification.is_ambiguous,
        "ambiguity_between": list(classification.ambiguity_between),
        "confidence": classification.confidence,
        "analyzer_kind": classification.analyzer_kind,
        "category_resolved_by": classification.category_resolved_by,
    }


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

    # -- session snapshots (task A1: continuation after a restart) ----------

    def export_session(self, task_id: str) -> dict:
        """JSON-safe snapshot of the CURRENT preparation session.

        Shape (schema_version=1): raw_request, analysis_kind/analysis_error,
        category_declined, answered_question_ids, spec (user_facts with
        evidence/origin, assumptions, declined, resolved values) and the
        FULL classification (scores included). Questions are NOT stored:
        they are rebuilt by _rebuild from the restored state.

        The result contains only str/list/bool/None/number values — safe
        for json.dumps and for the history state_json blob. Raises KeyError
        for an unknown task_id (same contract as get()).
        """
        with self._lock:
            session = self._sessions.get(task_id)
            if session is None:
                raise KeyError(f"Unknown task_id: {task_id!r}")
            spec = session.spec
            return {
                "schema_version": SESSION_SNAPSHOT_VERSION,
                "task_id": task_id,
                "raw_request": spec.raw_request,
                "analysis_kind": session.analysis_kind,
                "analysis_error": session.analysis_error,
                "category_declined": session.category_declined,
                "answered_question_ids": sorted(session.answered_question_ids),
                "spec": {
                    "user_facts": [
                        {
                            "field": fact.field.value,
                            "value": _json_value(fact.value),
                            "origin": fact.origin,
                            "evidence": fact.evidence,
                        }
                        for fact in spec.user_facts.values()
                    ],
                    "assumptions": [
                        {
                            "field": assumption.field.value,
                            "value": _json_value(assumption.value),
                            "inferred_by": assumption.inferred_by,
                            "reason": assumption.reason,
                        }
                        for assumption in spec.assumptions.values()
                    ],
                    "declined": sorted(
                        item.value for item in spec.declined_fields
                    ),
                    "values": {
                        field.value: _json_value(spec.value(field))
                        for field in TaskField
                    },
                },
                "classification": _classification_snapshot(session.classification),
            }

    def restore_session(self, snapshot, task_id: Optional[str] = None) -> str:
        """Restore a session from a snapshot; returns the task_id to use.

        STRICT validation BEFORE any state change: a damaged snapshot raises
        :class:`TaskPreparationError` with a Russian message and NOTHING is
        stored (a damaged snapshot is never silently turned into an empty
        task). ``snapshot`` may be the dict itself or its JSON text (a broken
        JSON string is reported as a damaged snapshot, not a crash).

        ``task_id`` overrides the snapshot's task_id (explicit None takes the
        snapshot's value). Questions are NOT restored: they are rebuilt by
        _rebuild from the restored spec/classification, so the same open
        questions appear with the same stable ids. Stage 3.1 semantics are
        untouched: the restored session answers through the same validated
        apply-path as a live one.
        """
        if isinstance(snapshot, str):
            try:
                snapshot = json.loads(snapshot)
            except json.JSONDecodeError:
                raise TaskPreparationError(
                    "Снимок сессии повреждён: некорректный JSON"
                ) from None
        if not isinstance(snapshot, dict):
            raise _damaged(
                f"ожидался JSON-объект, получено {type(snapshot).__name__}"
            )
        _check_unknown_keys(snapshot, _SNAPSHOT_TOP_KEYS, "снимка сессии")

        version = snapshot.get("schema_version")
        if version != SESSION_SNAPSHOT_VERSION:
            raise _damaged(
                f"неподдерживаемая schema_version: {version!r} "
                f"(ожидается {SESSION_SNAPSHOT_VERSION})"
            )

        if task_id is None:
            task_id = snapshot.get("task_id")
        if not isinstance(task_id, str) or not task_id.strip():
            raise _damaged("некорректный task_id (ожидается непустая строка)")
        task_id = task_id.strip()

        raw_request = snapshot.get("raw_request")
        if not isinstance(raw_request, str) or not raw_request.strip():
            raise _damaged(
                "некорректный raw_request (ожидается непустая строка)"
            )
        analysis_kind = snapshot.get("analysis_kind")
        if not isinstance(analysis_kind, str) or not analysis_kind.strip():
            raise _damaged("некорректный analysis_kind (ожидается непустая строка)")
        analysis_error = snapshot.get("analysis_error")
        if analysis_error is not None and not isinstance(analysis_error, str):
            raise _damaged("некорректный analysis_error (ожидается строка или null)")
        category_declined = snapshot.get("category_declined")
        if not isinstance(category_declined, bool):
            raise _damaged("некорректный category_declined (ожидается true/false)")
        answered_raw = snapshot.get("answered_question_ids")
        if not isinstance(answered_raw, list) or not all(
            isinstance(item, str) and item.strip() for item in answered_raw
        ):
            raise _damaged(
                "некорректный answered_question_ids (ожидается список строк)"
            )
        # These two must be EXPLICIT (export always writes them): a missing
        # key could otherwise silently hide a failed analysis or a
        # classification.
        for required_key in ("analysis_error", "classification"):
            if required_key not in snapshot:
                raise _damaged(f"отсутствует поле снимка сессии: {required_key}")

        spec_block = _require_dict(snapshot.get("spec"), "блок spec")
        _check_unknown_keys(spec_block, _SNAPSHOT_SPEC_KEYS, "spec")
        _check_missing_keys(spec_block, _SNAPSHOT_SPEC_KEYS, "spec")

        facts: list[tuple[TaskField, object, str, str]] = []
        facts_raw = spec_block.get("user_facts")
        if not isinstance(facts_raw, list):
            raise _damaged("некорректный блок user_facts (ожидается список)")
        for item in facts_raw:
            item = _require_dict(item, "элемент user_facts")
            _check_unknown_keys(item, _USER_FACT_KEYS, "user_facts")
            _check_missing_keys(item, _USER_FACT_KEYS, "user_facts")
            field = _parse_field_name(item["field"])
            origin = item["origin"]
            if origin not in ("request", "answer"):
                raise _damaged(
                    f"некорректный origin у поля {field.value!r}: {origin!r}"
                )
            evidence = item["evidence"]
            if not isinstance(evidence, str):
                raise _damaged(f"некорректный evidence у поля {field.value!r}")
            value = _parse_snapshot_value(item["value"], field.value)
            facts.append((field, value, origin, evidence))

        assumptions: list[tuple[TaskField, object, str, str]] = []
        assumptions_raw = spec_block.get("assumptions")
        if not isinstance(assumptions_raw, list):
            raise _damaged("некорректный блок assumptions (ожидается список)")
        for item in assumptions_raw:
            item = _require_dict(item, "элемент assumptions")
            _check_unknown_keys(item, _ASSUMPTION_KEYS, "assumptions")
            _check_missing_keys(item, _ASSUMPTION_KEYS, "assumptions")
            field = _parse_field_name(item["field"])
            inferred_by = item["inferred_by"]
            if not isinstance(inferred_by, str) or not inferred_by.strip():
                raise _damaged(f"некорректный inferred_by у поля {field.value!r}")
            reason = item["reason"]
            if not isinstance(reason, str):
                raise _damaged(f"некорректный reason у поля {field.value!r}")
            value = _parse_snapshot_value(item["value"], field.value)
            assumptions.append((field, value, inferred_by, reason))

        declined_raw = spec_block.get("declined")
        if not isinstance(declined_raw, list):
            raise _damaged("некорректный блок declined (ожидается список)")
        declined = [_parse_field_name(name) for name in declined_raw]

        # `values` is the resolved-value view (informational); its structure
        # is validated (list only for multi-value fields), but the session
        # is rebuilt from facts/assumptions, never from `values`.
        values_raw = spec_block.get("values")
        if not isinstance(values_raw, dict):
            raise _damaged("некорректный блок values (ожидается объект)")
        for name, value in values_raw.items():
            field = _parse_field_name(name)
            if value is None:
                continue
            if field in MULTI_VALUE_FIELDS:
                if isinstance(value, str):
                    continue
                if isinstance(value, list) and all(
                    isinstance(item, str) for item in value
                ):
                    continue
            elif isinstance(value, str):
                continue
            raise _damaged(f"некорректное значение в values для поля {name!r}")

        classification_raw = snapshot.get("classification")
        classification = (
            _parse_classification_block(classification_raw)
            if classification_raw is not None
            else None
        )

        # ---- everything validated: build and store the restored session ----
        spec = TaskSpec(raw_request=raw_request)
        for field, value, origin, evidence in facts:
            try:
                spec.set_user_fact(field, value, origin=origin, evidence=evidence)
            except TaskSpecError as exc:  # pragma: no cover - pre-validated
                raise _damaged(str(exc)) from None
        for field, value, inferred_by, reason in assumptions:
            spec.add_assumption(field, value, inferred_by=inferred_by, reason=reason)
        for field in declined:
            spec.declare_declined(field)
        session = _Session(
            spec=spec,
            classification=classification,
            analysis_kind=analysis_kind,
            analysis_error=analysis_error,
            category_declined=category_declined,
            answered_question_ids=set(answered_raw),
            question_by_id={},  # rebuilt right below, like submit() does
        )
        with self._lock:
            self._sessions[task_id] = session
        # Rebuild the open questions NOW (same pattern as submit()): the
        # restored session must accept answers to open questions immediately,
        # without requiring an intermediate get().
        self._rebuild(task_id, session)
        return task_id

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
