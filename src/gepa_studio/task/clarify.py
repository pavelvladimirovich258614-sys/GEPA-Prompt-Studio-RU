"""Clarification Engine: questions about missing information.

Rules:

- Questions are generated ONLY for fields that are actually missing —
  a question never repeats: a field already answered, already declined or
  already filled (by request or analyzer) gets no question.
- Required questions (block the "ready" state) come from the category's
  required fields; optional questions are nice-to-have and capped after the
  required ones.
- Ambiguous or unknown category adds a required category question.
- An analyzer ASSUMPTION is offered as an optional CONFIRMATION question
  ("мы предположили ... — подтвердите"), so an assumption can become a user
  fact only through the user's answer.
- Decline ("не знаю", None, "пропустить") is recorded and never asked again;
  no value is invented for a declined field.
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
    required: required questions must be answered or declined before the
              task can become "ready"; optional ones never block.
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

        # 3. Required fields that are missing (value absent, not declined).
        for field in classification.required_fields:
            if spec.is_declined(field) or spec.has_value(field):
                continue
            if already_built(f"q:{field.value}"):
                continue
            questions.append(self._field_question(spec, field, required=True))
            if len(questions) >= max_questions:
                return tuple(questions)

        # 4. Optional fields, incl. confirmation of labeled assumptions.
        for field in classification.optional_fields:
            if len(questions) >= max_questions:
                break
            if spec.is_declined(field) or spec.is_user_confirmed(field):
                continue
            if already_built(f"q:{field.value}"):
                continue
            questions.append(self._field_question(spec, field, required=False))

        # 5. Confirmation of assumptions on REQUIRED fields: the assumption
        #    satisfies the required status (step 3 skipped it), but the user
        #    still gets a chance to confirm or correct it (optional).
        for field in classification.required_fields:
            if len(questions) >= max_questions:
                break
            if spec.is_declined(field) or spec.is_user_confirmed(field):
                continue
            if spec.assumptions.get(field) is None:
                continue  # fully missing — already asked at step 3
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
