"""Clarification Engine: questions about missing information.

Rules (revision 1):

- A question never repeats: a field already answered (user fact), already
  declined or already confirmed by the user gets no question. A pending
  (unanswered) question stays open — persistence, not repetition.
- REQUIRED questions block readiness and come from the category's required
  fields. A required field filled only by an analyzer ASSUMPTION gets a
  REQUIRED confirmation question: an assumption is not a user fact and
  never satisfies a required field by itself.
- Optional fields (and assumptions on them) are asked as optional,
  non-blocking questions, capped after the required ones.
- Ambiguous or unknown category adds a required category question.
- Decline ("не знаю", None, "пропустить") is recorded and never asked
  again; no value is invented for a declined field. Declining a required
  field does NOT make the task ready — the service reports explicit
  incompleteness (see service.py status semantics).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Sequence

from .spec import FIELD_TITLES_RU, TaskField, TaskSpec
from .classify import (
    AMBIGUITY_EPSILON,
    CATEGORY_BY_ID,
    UNKNOWN_CATEGORY,
    TaskClassification,
)

#: Sentinel field of the category question (not a TaskSpec field).
CATEGORY_FIELD = "__category__"

#: Answer strings (lower-cased) that mean "the user declines / doesn't know".
DECLINE_MARKERS = frozenset(
    {"не знаю", "не знаю точно", "нет данных", "не важно", "не указывать",
     "пропустить", "пропуск", "-", ""}
)

_QUESTION_TEXTS: dict[TaskField, str] = {
    TaskField.GOAL: "Какова основная цель задачи? Опишите одним предложением.",
    TaskField.AUDIENCE: "Для кого предназначен результат?",
    TaskField.SOURCE_DATA: "Какие исходные данные, материалы или контекст есть для задачи?",
    TaskField.OUTPUT_FORMAT: "В каком виде или формате нужен результат?",
    TaskField.OUTPUT_LANGUAGE: "На каком языке должен быть результат?",
    TaskField.TARGET_MODEL: "Для какой модели или сервиса готовится промпт?",
    TaskField.EVALUATION_CRITERIA: "По каким критериям будем оценивать качество результата?",
    TaskField.CONSTRAINTS: "Есть ли ограничения, которые нужно соблюсти?",
}

_CATEGORY_QUESTION_TEXT = "Не удалось однозначно определить тип задачи. Что нужно получить?"
_CATEGORY_HINT = "Можно перечислить несколько вариантов через запятую, если нужны оба."


def is_decline(answer) -> bool:
    """True when the answer explicitly declines (None, empty, "не знаю"...)."""
    if answer is None:
        return True
    if not isinstance(answer, str):
        return False
    return " ".join(answer.split()).lower() in DECLINE_MARKERS


@dataclass(frozen=True)
class ClarificationQuestion:
    """One question to the user.

    field: TaskField value or CATEGORY_FIELD.
    required: blocks readiness until answered WITH a value; declining it
              keeps the task explicitly incomplete (never silently ready).
    options/option_titles: for the category question (ambiguous case).
    """

    question_id: str
    field: str
    text: str
    required: bool
    options: tuple[str, ...] = ()
    option_titles: tuple[str, ...] = ()
    hint: str = ""


class ClarificationEngine:
    """Builds non-repeating clarification questions from spec + classification."""

    kind = "rule"

    def build_questions(
        self,
        spec: TaskSpec,
        classification: TaskClassification,
        *,
        answered_question_ids: frozenset[str] = frozenset(),
        max_questions: int = 8,
    ) -> tuple[ClarificationQuestion, ...]:
        """Build the CURRENT open questions.

        A question is suppressed when its field is answered (value present),
        explicitly declined, or the same question was already answered in an
        earlier round (category question). A pending (unanswered) question
        from an earlier round stays open — it may also become required after
        the category is resolved; that is persistence, not repetition.
        """
        if max_questions < 1:
            raise ValueError("max_questions must be >= 1")
        questions: list[ClarificationQuestion] = []
        built_ids: set[str] = set()

        def already_built(qid: str) -> bool:
            if qid in built_ids:
                return True
            built_ids.add(qid)
            return False

        # 1. Ambiguous category -> required choice between the top candidates.
        if classification.is_ambiguous:
            candidates = classification.ambiguity_between
            if "q:category" not in answered_question_ids:
                questions.append(ClarificationQuestion(
                    question_id="q:category",
                    field=CATEGORY_FIELD,
                    text=_CATEGORY_QUESTION_TEXT,
                    required=True,
                    options=candidates,
                    option_titles=tuple(
                        CATEGORY_BY_ID[c].title_ru for c in candidates
                    ),
                    hint=_CATEGORY_HINT,
                ))

        # 2. Unknown category -> required free-text description of the goal
        #    type (the answer is re-classified against the catalog). Asked
        #    only until answered or declined.
        elif (
            classification.primary == UNKNOWN_CATEGORY
            and "q:category" not in answered_question_ids
        ):
            questions.append(ClarificationQuestion(
                question_id="q:category",
                field=CATEGORY_FIELD,
                text=_CATEGORY_QUESTION_TEXT,
                required=True,
                hint="Опишите своими словами, что нужно получить, например: "
                     "«промпт для генерации фото», «скрипт на Python».",
            ))

        # 3. Required fields that are NOT confirmed by the user. A field
        #    filled only by an analyzer ASSUMPTION also gets a question here
        #    (revision 1): a required value must be confirmed or corrected by
        #    the user before the task is ready — an assumption alone never
        #    satisfies a required field.
        for field in classification.required_fields:
            if spec.is_declined(field) or spec.is_user_confirmed(field):
                continue
            if already_built(f"q:{field.value}"):
                continue
            questions.append(self._field_question(spec, field, required=True))
            if len(questions) >= max_questions:
                return tuple(questions)

        # 4. Optional fields, incl. confirmation of labeled assumptions
        #    (optional assumptions may stay labeled and never block).
        for field in classification.optional_fields:
            if len(questions) >= max_questions:
                break
            if spec.is_declined(field) or spec.is_user_confirmed(field):
                continue
            if already_built(f"q:{field.value}"):
                continue
            questions.append(self._field_question(spec, field, required=False))

        return tuple(questions)

    # ------------------------------------------------------------------

    @staticmethod
    def _field_question(
        spec: TaskSpec, field: TaskField, *, required: bool
    ) -> ClarificationQuestion:
        # A field holding an ASSUMPTION (no user fact) gets a confirmation
        # hint: the assumption is labeled, and answering turns it into a fact.
        assumption = spec.assumptions.get(field)
        hint = ""
        if assumption is not None:
            value = assumption.value
            shown = value if isinstance(value, str) else "; ".join(value)
            hint = (f"Предположение анализатора ({assumption.inferred_by}): "
                    f"«{shown}». {assumption.reason}")
        return ClarificationQuestion(
            question_id=f"q:{field.value}",
            field=field.value,
            text=_QUESTION_TEXTS[field],
            required=required,
            hint=hint,
        )
