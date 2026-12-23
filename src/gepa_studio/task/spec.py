"""Typed task description for Stage 3.1 (preparation and clarification).

Honesty rules encoded here:

- Facts the USER actually stated (in the request or in an answer) are stored
  in `user_facts` and carry the literal evidence they were derived from.
- Values INFERRED by an analyzer (rule-based or model-based) are stored in
  `assumptions`, separately from user facts, and are always labeled with
  `inferred_by` and a reason. An assumption never overwrites a user fact.
- A field the user explicitly declined ("не знаю" / skipped) is recorded in
  `declined` and never invented.
- The description NEVER claims data the user did not provide.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field as dc_field
from enum import Enum
from typing import Iterable, Optional, Union

FieldValue = Union[str, tuple[str, ...]]


class TaskField(str, Enum):
    """Typed fields of a task description."""

    GOAL = "goal"                                  # цель
    AUDIENCE = "audience"                          # аудитория
    SOURCE_DATA = "source_data"                    # исходные данные
    CONSTRAINTS = "constraints"                    # ограничения
    OUTPUT_FORMAT = "output_format"                # формат результата
    OUTPUT_LANGUAGE = "output_language"            # язык результата
    TARGET_MODEL = "target_model"                  # целевая модель
    EVALUATION_CRITERIA = "evaluation_criteria"    # критерии оценки


#: Fields that hold several values at once (the rest hold exactly one).
MULTI_VALUE_FIELDS = frozenset(
    {TaskField.SOURCE_DATA, TaskField.CONSTRAINTS, TaskField.EVALUATION_CRITERIA}
)

#: Fields whose values are SOURCE MATERIALS (code, documents, structured
#: data): whitespace, newlines and indentation are meaningful and are
#: preserved VERBATIM (revision 1). Prose fields are whitespace-collapsed.
PRESERVE_WHITESPACE_FIELDS = frozenset({TaskField.SOURCE_DATA})

#: Field titles in Russian (user-facing).
FIELD_TITLES_RU: dict[TaskField, str] = {
    TaskField.GOAL: "Цель",
    TaskField.AUDIENCE: "Аудитория",
    TaskField.SOURCE_DATA: "Исходные данные",
    TaskField.CONSTRAINTS: "Ограничения",
    TaskField.OUTPUT_FORMAT: "Формат результата",
    TaskField.OUTPUT_LANGUAGE: "Язык результата",
    TaskField.TARGET_MODEL: "Целевая модель",
    TaskField.EVALUATION_CRITERIA: "Критерии оценки",
}


class TaskSpecError(ValueError):
    """Invalid value or operation for a task description."""


@dataclass(frozen=True)
class UserFact:
    """A value the USER actually stated.

    origin: "request" (extracted from the raw request, evidence quotes it)
            or "answer" (given in reply to a clarification question).
    evidence: the literal user text the value is based on.
    """

    field: TaskField
    value: FieldValue
    origin: str
    evidence: str


@dataclass(frozen=True)
class Assumption:
    """A value INFERRED by an analyzer, never by the user.

    inferred_by: analyzer kind ("rule", "provider:<model>", ...).
    Kept strictly separate from user facts; a user fact on the same field
    replaces (supersedes) the assumption.
    """

    field: TaskField
    value: FieldValue
    inferred_by: str
    reason: str


def _clean_single(value, field_name: str) -> str:
    if not isinstance(value, str):
        raise TaskSpecError(
            f"{field_name} must be a string, got {type(value).__name__}"
        )
    cleaned = " ".join(value.split())
    if not cleaned:
        raise TaskSpecError(f"{field_name} must not be empty")
    return cleaned


def _clean_preserved(value, field_name: str) -> str:
    """Clean a SOURCE-MATERIAL value WITHOUT destroying its formatting.

    Code, documents and structured data keep their newlines, indentation
    and significant internal spaces (revision 1). Only line endings are
    normalized and outer whitespace is trimmed.
    """
    if not isinstance(value, str):
        raise TaskSpecError(
            f"{field_name} must be a string, got {type(value).__name__}"
        )
    cleaned = value.replace("\r\n", "\n").replace("\r", "\n").strip()
    if not cleaned:
        raise TaskSpecError(f"{field_name} must not be empty")
    return cleaned


def clean_field_value(value, field: TaskField) -> FieldValue:
    """Validate and normalize a value according to the field's semantics.

    Public on purpose: the service pre-validates answer values WITHOUT
    mutating the spec (revision 1: validate the whole package, then apply).
    """
    if field in MULTI_VALUE_FIELDS:
        if isinstance(value, str):
            items = (value,)
        elif isinstance(value, (tuple, list)):
            items = tuple(value)
        else:
            raise TaskSpecError(
                f"{field.value} must be a string or a sequence of strings, "
                f"got {type(value).__name__}"
            )
        clean_one = (
            _clean_preserved if field in PRESERVE_WHITESPACE_FIELDS else _clean_single
        )
        cleaned = tuple(clean_one(v, field.value) for v in items)
        if not cleaned:
            raise TaskSpecError(f"{field.value} must contain at least one value")
        return cleaned
    if field in PRESERVE_WHITESPACE_FIELDS:
        return _clean_preserved(value, field.value)
    return _clean_single(value, field.value)


@dataclass
class TaskSpec:
    """Typed task description: request + facts + assumptions + gaps.

    `raw_request` is immutable user input. All other values live in one of
    three buckets: user facts (user's own statements), assumptions (labeled
    analyzer output) and declined fields (user explicitly skipped).
    """

    raw_request: str
    user_facts: dict[TaskField, UserFact] = dc_field(default_factory=dict)
    assumptions: dict[TaskField, Assumption] = dc_field(default_factory=dict)
    _declined: set[TaskField] = dc_field(default_factory=set)

    def __post_init__(self):
        if not isinstance(self.raw_request, str) or not self.raw_request.strip():
            raise TaskSpecError("raw_request must be a non-empty string")

    # -- writes ------------------------------------------------------------

    def set_user_fact(
        self, field: TaskField, value, *, origin: str, evidence: str = ""
    ) -> UserFact:
        """Record a user-stated value. Replaces any assumption on the field."""
        if origin not in ("request", "answer"):
            raise TaskSpecError(f"origin must be 'request' or 'answer', got {origin!r}")
        cleaned = clean_field_value(value, field)
        fact = UserFact(field=field, value=cleaned, origin=origin, evidence=evidence)
        self.user_facts[field] = fact
        # A user fact supersedes the assumption: separate storage means the
        # assumption is removed, not silently shadowed.
        self.assumptions.pop(field, None)
        self._declined.discard(field)
        return fact

    def add_assumption(
        self, field: TaskField, value, *, inferred_by: str, reason: str = ""
    ) -> Optional[Assumption]:
        """Record a labeled analyzer assumption.

        Ignored when the user already stated a value for this field (a
        user fact can never be overwritten by an analyzer).
        """
        if not inferred_by or not isinstance(inferred_by, str):
            raise TaskSpecError("inferred_by must be a non-empty string")
        if field in self.user_facts:
            return None
        cleaned = clean_field_value(value, field)
        assumption = Assumption(
            field=field, value=cleaned, inferred_by=inferred_by, reason=reason
        )
        self.assumptions[field] = assumption
        return assumption

    def declare_declined(self, field: TaskField) -> None:
        """Record that the user explicitly skipped this field ("не знаю")."""
        self._declined.add(field)
        self.assumptions.pop(field, None)

    # -- reads -------------------------------------------------------------

    def value(self, field: TaskField) -> Optional[FieldValue]:
        """Effective value: user fact if present, else assumption, else None."""
        fact = self.user_facts.get(field)
        if fact is not None:
            return fact.value
        assumption = self.assumptions.get(field)
        if assumption is not None:
            return assumption.value
        return None

    def is_user_confirmed(self, field: TaskField) -> bool:
        """True when the value comes from the user (fact), not an analyzer."""
        return field in self.user_facts

    def is_declined(self, field: TaskField) -> bool:
        return field in self._declined

    def has_value(self, field: TaskField) -> bool:
        return field in self.user_facts or field in self.assumptions

    @property
    def declined_fields(self) -> frozenset[TaskField]:
        return frozenset(self._declined)

    def missing(self, required: Iterable[TaskField]) -> tuple[TaskField, ...]:
        """Required fields with no value that the user has not declined."""
        return tuple(
            f
            for f in required
            if not self.has_value(f) and f not in self._declined
        )


# ---------------------------------------------------------------------------
# Requirements signature (workstream A, task A2)
# ---------------------------------------------------------------------------

#: Fields that define the SIGNIFICANT REQUIREMENTS of a prompt task. The
#: requirements signature hashes these resolved values TOGETHER with their
#: provenance: changing either a value or where it came from changes the
#: signature (and flags older prompt versions for review).
SIGNATURE_FIELDS: tuple[TaskField, ...] = (
    TaskField.GOAL,
    TaskField.AUDIENCE,
    TaskField.CONSTRAINTS,
    TaskField.OUTPUT_FORMAT,
    TaskField.OUTPUT_LANGUAGE,
    TaskField.EVALUATION_CRITERIA,
)

#: Version tag of the signature format (a format change must change signatures).
_SIGNATURE_PREFIX = "sig1:"


def requirements_signature(spec: TaskSpec) -> str:
    """Deterministic string hash of the significant requirement fields.

    Hashed per field: the field name, its provenance state ("user_fact",
    "assumption", "declined" or "missing") and the resolved value (multi-
    value fields keep their value order). The same value therefore hashes
    differently as a USER FACT vs a labeled analyzer ASSUMPTION, and a
    declined field differs from a simply missing one.

    Two specs with equal significant requirements always produce the same
    signature; any change to a significant requirement (value or
    provenance) changes it. Non-significant fields (target_model,
    source_data, raw_request wording) do NOT affect the signature.

    Returns a short string like ``"sig1:3f9c2a1b7d4e5f60"`` suitable for
    the ``task_signature`` column of prompt_versions.
    """
    parts: list[list] = []
    for field in SIGNATURE_FIELDS:
        if spec.is_declined(field):
            state, value = "declined", None
        else:
            fact = spec.user_facts.get(field)
            assumption = spec.assumptions.get(field)
            if fact is not None:
                state, value = "user_fact", fact.value
            elif assumption is not None:
                state, value = "assumption", assumption.value
            else:
                state, value = "missing", None
        if isinstance(value, tuple):
            value = list(value)
        parts.append([field.value, state, value])
    payload = json.dumps(parts, ensure_ascii=False, separators=(",", ":"))
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return _SIGNATURE_PREFIX + digest[:16]
