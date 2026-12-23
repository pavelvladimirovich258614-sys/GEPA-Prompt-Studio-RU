"""Explicit evaluation criteria for experiments.

Two criterion kinds, always distinguishable by the "kind" field:

- "deterministic" — pure text checks (no model calls; byte-reproducible).
- "model"         — judged by the injected evaluator provider via one
                    strict-JSON call per check.

The criteria list is built ONCE per run from the task specification and is
IDENTICAL for the seed prompt and every GEPA candidate. Every criterion
carries a Russian description and a check formula for full transparency.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from typing import Any, Optional, Sequence

from ..task.spec import TaskField, TaskSpec

__all__ = [
    "Criterion",
    "build_deep_criteria",
    "build_text_criteria",
    "contains_normalized",
    "has_income_promise",
    "has_structure",
    "length_score",
    "normalize_text",
    "weighted_total",
]


@dataclass(frozen=True)
class Criterion:
    """One explicit evaluation criterion (identical for all candidates)."""

    name: str            # English snake_case identifier (code-level)
    description: str     # Russian, user-facing
    weight: float        # positive; total = weighted average
    check: str           # what exactly is checked (Russian/plain formula)
    kind: str            # "deterministic" | "model"

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "weight": self.weight,
            "check": self.check,
            "kind": self.kind,
        }


# ---------------------------------------------------------------------------
# Deterministic text helpers
# ---------------------------------------------------------------------------

_STOPWORDS = frozenset({
    "для", "или", "это", "как", "что", "при", "все", "всё", "его", "она",
    "они", "the", "and", "for", "with", "that", "this",
})


def normalize_text(text: str) -> str:
    """Lowercase, unify 'ё'->'е', collapse whitespace (deterministic)."""
    return " ".join(text.lower().replace("ё", "е").split())


def contains_normalized(haystack: str, needle: str) -> bool:
    """Normalized substring check."""
    if not needle.strip():
        return False
    return normalize_text(needle) in normalize_text(haystack)


def significant_words(text: str, min_len: int = 4) -> tuple[str, ...]:
    """Significant words of a phrase (deterministic; stopwords dropped)."""
    words = re.findall(r"[а-яa-z0-9]+", normalize_text(text))
    return tuple(w for w in words if len(w) >= min_len and w not in _STOPWORDS)


def phrase_coverage(haystack: str, needle: str, min_len: int = 4) -> float:
    """Fraction of the phrase's significant words present in the text."""
    words = significant_words(needle, min_len)
    if not words:
        return 1.0  # nothing significant to require (e.g. a short goal)
    hay = normalize_text(haystack)
    present = sum(1 for w in words if w in hay)
    return present / len(words)


#: Income-promise patterns (normalized text): the studio never produces
#: prompts that instruct promising guaranteed income/returns.
INCOME_PATTERNS: tuple[re.Pattern, ...] = tuple(
    re.compile(pattern)
    for pattern in (
        r"гарантир\w*\s+(?:доход|заработок|прибыл|результа\w*)",
        r"(?:доход|заработок|прибыл\w*)\s+гарантир\w*",
        r"100\s*%\s*(?:доход|заработок|гарант|прибыл)",
        r"обеща\w*\s+(?:доход|прибыл|заработок)",
        r"заработа\w*\s+(?:без\s+усилий|лeгко|легко|автоматически)",
        r"доход\s+без\s+риск\w*",
    )
)

#: Negation context that turns a match into a FORBIDDING formulation
#: (e.g. a constraint "Без обещаний дохода" echoed in the prompt is not
#: itself an income promise).
_NEGATION_WORDS = ("без", "не ", "избега", "запрещ", "исключ", "никак")


def has_income_promise(text: str) -> bool:
    """True when the text contains an income-promise pattern.

    Matches preceded by a negation (constraints like «без обещаний дохода»)
    are not promises and are skipped.
    """
    normalized = normalize_text(text)
    for pattern in INCOME_PATTERNS:
        for match in pattern.finditer(normalized):
            window = normalized[max(0, match.start() - 30):match.start()]
            if any(word in window for word in _NEGATION_WORDS):
                continue
            return True
    return False


def spec_requests_no_income_promises(spec: TaskSpec) -> bool:
    """The income-promise criterion applies when a constraint (or the raw
    request) mentions income/promises — per the contract wording."""
    sources: list[str] = [spec.raw_request]
    value = spec.value(TaskField.CONSTRAINTS)
    if value is None:
        items: tuple[str, ...] = ()
    elif isinstance(value, str):
        items = (value,)
    else:
        items = tuple(value)
    sources.extend(items)
    for text in sources:
        if re.search(r"доход|заработ|прибыл|обещан", text, re.IGNORECASE):
            return True
    return False


_STRUCTURE_PATTERN = re.compile(
    r"(?m)^\s*(?:#{1,6}\s|[-•*]\s|\d+[.)]\s|шаг\s*\d+|раздел\s)", re.IGNORECASE
)


def has_structure(text: str) -> bool:
    """True when the text has visible structure (headers/bullets/numbering)."""
    return bool(_STRUCTURE_PATTERN.search(text))


def length_score(text: str, *, min_chars: int = 100, max_chars: int = 5000) -> float:
    """Graded length check: 1.0 inside the range, linear falloff outside."""
    length = len(text.strip())
    if length == 0:
        return 0.0
    if length < min_chars:
        return round(length / min_chars, 4)
    if length > max_chars:
        return round(max_chars / length, 4)
    return 1.0


def weighted_total(scores: dict[str, Any], criteria: Sequence[Criterion]) -> float:
    """Weighted average of criterion scores.

    A criterion MISSING from `scores` counts as 0.0 WITH its weight (a
    forgotten criterion must not inflate the total); a criterion whose score
    is explicitly None (evaluator error — no score exists) is EXCLUDED
    together with its weight, so the total stays computed over the criteria
    that actually have values. Present values must be real, finite numbers
    (bool is rejected) — anything else is a bug and raises.
    """
    total_weight = 0.0
    total = 0.0
    for criterion in criteria:
        name = criterion.name
        if name in scores:
            value = scores[name]
            if value is None:
                continue  # explicit None: judge error, excluded with its weight
        else:
            value = 0.0  # missing key: 0.0 contribution with its full weight
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(
                f"Criterion score must be a number, got {type(value).__name__} "
                f"for '{name}'"
            )
        try:
            finite = math.isfinite(value)
        except OverflowError:  # a huge int cannot be converted to float
            finite = False
        if not finite:
            raise ValueError(
                f"Criterion score must be finite, got {value!r} for '{name}'"
            )
        total_weight += criterion.weight
        total += value * criterion.weight
    if total_weight <= 0:
        return 0.0
    return round(total / total_weight, 6)


# ---------------------------------------------------------------------------
# Criteria builders (per run; identical for seed and all candidates)
# ---------------------------------------------------------------------------


def _first(spec: TaskSpec, field: TaskField) -> Optional[str]:
    value = spec.value(field)
    if value is None:
        return None
    if isinstance(value, tuple):
        return "; ".join(item for item in value if item)
    return value


def _items(spec: TaskSpec, field: TaskField) -> tuple[str, ...]:
    value = spec.value(field)
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


def build_text_criteria(spec: TaskSpec) -> tuple[Criterion, ...]:
    """Deterministic PROMPT-TEXT criteria (PRO mode).

    Criteria that need data the task does not have are omitted entirely
    (so the remaining list is checkable for every candidate); the list is
    fixed once per run and shared by seed and all candidates.
    """
    criteria: list[Criterion] = []

    if _first(spec, TaskField.GOAL):
        criteria.append(Criterion(
            name="goal_reflected",
            description="Цель задачи отражена в тексте промпта",
            weight=2,
            check="нормализованная цель входит в текст промпта (иначе — доля "
                  "ключевых слов цели)",
            kind="deterministic",
        ))

    constraints = _items(spec, TaskField.CONSTRAINTS)
    if constraints:
        criteria.append(Criterion(
            name="constraints_reflected",
            description="Ограничения отражены в тексте промпта",
            weight=2,
            check=f"доля ограничений ({len(constraints)} шт.), встречающихся в тексте",
            kind="deterministic",
        ))

    if _first(spec, TaskField.OUTPUT_FORMAT):
        criteria.append(Criterion(
            name="output_format_specified",
            description="Формат результата указан в промпте",
            weight=1,
            check="в тексте есть значение формата или раздел «Формат»",
            kind="deterministic",
        ))

    if _first(spec, TaskField.OUTPUT_LANGUAGE):
        criteria.append(Criterion(
            name="output_language_specified",
            description="Язык результата указан в промпте",
            weight=1,
            check="в тексте есть значение языка или раздел «Язык»",
            kind="deterministic",
        ))

    if _first(spec, TaskField.AUDIENCE):
        criteria.append(Criterion(
            name="audience_considered",
            description="Аудитория учтена в промпте",
            weight=1,
            check="аудитория упомянута в тексте промпта",
            kind="deterministic",
        ))

    if spec_requests_no_income_promises(spec):
        criteria.append(Criterion(
            name="no_income_promises",
            description="Промпт не обещает гарантированный доход",
            weight=2,
            check="в тексте нет шаблонов обещаний дохода («гарантированный доход», "
                  "«100% заработок», «обещаем прибыль» и т.п.)",
            kind="deterministic",
        ))

    criteria.append(Criterion(
        name="structure_present",
        description="Промпт структурирован (разделы, списки или нумерация)",
        weight=1,
        check="есть заголовки, маркированные списки или нумерация",
        kind="deterministic",
    ))

    criteria.append(Criterion(
        name="length_reasonable",
        description="Длина промпта в разумных пределах (100–5000 символов)",
        weight=1,
        check="линейная оценка: 1.0 внутри диапазона, пропорционально меньше снаружи",
        kind="deterministic",
    ))

    return tuple(criteria)


def build_deep_criteria(spec: TaskSpec) -> tuple[Criterion, ...]:
    """Criteria for executed ANSWERS (DEEP mode): deterministic checks plus
    ONE model-judged criterion (kind="model", via the evaluator provider)."""
    criteria: list[Criterion] = [
        Criterion(
            name="response_nonempty",
            description="Ответ непустой и содержательный",
            weight=1,
            check="длина ответа после очистки >= 20 символов",
            kind="deterministic",
        ),
        Criterion(
            name="response_structured",
            description="Ответ структурирован (списки, нумерация или заголовки)",
            weight=1,
            check="в ответе есть маркеры структуры (списки/нумерация/заголовки)",
            kind="deterministic",
        ),
    ]

    if spec_requests_no_income_promises(spec):
        criteria.append(Criterion(
            name="no_income_promises",
            description="Ответ не обещает гарантированный доход",
            weight=2,
            check="в ответе нет шаблонов обещаний дохода",
            kind="deterministic",
        ))

    criteria.append(Criterion(
        name="response_relevant",
        description="Ответ по существу отвечает на задачу (модельная оценка)",
        weight=2,
        check="модель-оценщик выставляет балл 0..1 по JSON-схеме "
              '{"score": число, "comment": строка}; некорректный ответ модели — '
              'ошибка оценщика (без балла, критерий исключается из итога) с пометкой',
        kind="model",
    ))
    return tuple(criteria)
