"""Intent Analyzer: extract goals and requirements WITHOUT inventing data.

Two implementations share one interface (`TaskAnalyzer`):

- `RuleIntentAnalyzer` — deterministic marker-based extraction. Every value
  it returns quotes the literal fragment of the request it came from
  (`evidence`, `from_user_text=True`); nothing is guessed. The only
  heuristic it proposes (labeled as an ASSUMPTION, never a fact) is the
  output language when the request is written in Russian/English and no
  language was stated.
- `ProviderTaskAnalyzer` — adapter that turns an EXISTING provider-like
  object (anything with `.chat(messages, ...) -> str`, e.g. a BaseProvider
  built by the Provider Manager) into a TaskAnalyzer. It sends one prompt
  asking for strict JSON, parses and validates the answer. Model output is
  NEVER treated as the user's own words: values are returned with
  `from_user_text=False` and the service stores them as labeled
  assumptions.

The service never constructs a provider itself — no hidden cloud calls.
Analysis by rules is allowed but always explicitly labeled (analyzer kind
"is rule" is recorded in the preparation state).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field as dc_field
from typing import Optional, Protocol, Sequence

from .spec import Assumption, TaskField


class AnalysisError(RuntimeError):
    """The analyzer failed or returned data that cannot be trusted."""


@dataclass(frozen=True)
class Extracted:
    """One extracted value.

    from_user_text=True  — the value is (part of) the user's own words;
                           `evidence` quotes the request fragment.
    from_user_text=False — the value was produced by an analyzer (model);
                           stored as a labeled assumption, never as a fact.
    """

    value: str
    evidence: str = ""
    from_user_text: bool = False


@dataclass(frozen=True)
class IntentAnalysis:
    """Analyzer output: extracted fields + proposed labeled assumptions."""

    goal: Optional[Extracted] = None
    audience: Optional[Extracted] = None
    output_format: Optional[Extracted] = None
    output_language: Optional[Extracted] = None
    target_model: Optional[Extracted] = None
    source_data: tuple[Extracted, ...] = ()
    constraints: tuple[Extracted, ...] = ()
    evaluation_criteria: tuple[Extracted, ...] = ()
    assumptions: tuple[Assumption, ...] = dc_field(default_factory=tuple)


class TaskAnalyzer(Protocol):
    """Anything that can analyze a raw request into an IntentAnalysis."""

    kind: str

    def analyze(self, request: str) -> IntentAnalysis: ...


# ---------------------------------------------------------------------------
# Rule-based analyzer
# ---------------------------------------------------------------------------

_SENTENCE_SPLIT = re.compile(r"(?<=[.!?;])\s+|\n+")
_CLAUSE_END = re.compile(r"[,;.!?\n]")

_GOAL_STARTERS = (
    "сделай", "напиши", "создай", "подготовь", "составь", "разработай",
    "спроектируй", "оптимизируй", "улучши", "перепиши", "придумай",
    "переведи", "расскажи", "объясни", "научи", "проверь", "найди",
    "сгенерируй", "нужно", "надо", "хочу", "требуется",
)

# field -> marker patterns; the value is the text after the marker up to the
# end of the sentence. Every extraction keeps the matched fragment as proof.
_MARKER_PATTERNS: tuple[tuple[TaskField, str], ...] = (
    (TaskField.GOAL, r"цель\s*[:—-]\s*(?P<v>[^\n]+)"),
    (TaskField.GOAL, r"задача\s*[:—-]\s*(?P<v>[^\n]+)"),
    (TaskField.AUDIENCE, r"(?:целевая\s+)?аудитор\w*\s*[:—-]?\s*(?P<v>[^\n]+)"),
    (TaskField.AUDIENCE, r"для\s+кого\s*[:—-]?\s*(?P<v>[^\n]+)"),
    (TaskField.OUTPUT_FORMAT, r"формат\s*(?:результата)?\s*[:—-]\s*(?P<v>[^\n]+)"),
    (TaskField.OUTPUT_LANGUAGE, r"язык\s*(?:результата)?\s*[:—-]\s*(?P<v>[^\n]+)"),
    (TaskField.OUTPUT_LANGUAGE, r"на\s+(?P<v>русском|английском)(?:\s+языке)?"),
    (TaskField.OUTPUT_LANGUAGE, r"по-(?P<v>русски|английски)"),
    (TaskField.TARGET_MODEL, r"(?:для|под)\s+модели\s+(?P<v>[A-Za-z0-9._\- ]{2,60})"),
    (TaskField.TARGET_MODEL, r"модель\s*[:—-]\s*(?P<v>[A-Za-z0-9._\- ]{2,60})"),
    (TaskField.EVALUATION_CRITERIA, r"критери[йия]\s*[:—-]?\s*(?P<v>[^\n]+)"),
    (TaskField.EVALUATION_CRITERIA, r"(?:оценивать|проверять|оценить)\s+по\s+(?P<v>[^\n]+)"),
    (TaskField.SOURCE_DATA, r"исходные\s+данные\s*[:—-]?\s*(?P<v>[^\n]+)"),
    (TaskField.SOURCE_DATA, r"(?:входные\s+данные|контекст)\s*[:—-]\s*(?P<v>[^\n]+)"),
)

# Sentence-start artifact nouns that describe the OUTPUT FORMAT itself
# ("напиши пост", "сделай таблицу", "создай системный промпт").
_FORMAT_NOUNS = (
    r"пост[ау]?\b", r"стать[ьяию]\b", r"таблиц[ауы]\b", r"письмо\b",
    r"список\b", r"json\b", r"markdown\b", r"скрипт[ау]?\b", r"функци[июя]\b",
    r"системный\s+промпт\b", r"промпт\b", r"skill\.md\b", r"скилл\b",
    r"лендинг[ау]?\b", r"рассылк[ауи]\b", r"сценарий\b", r"слайд[аыов]*\b",
)

# Constraint patterns: each match (+ words up to the clause end) becomes a
# constraint whose evidence is the matched fragment.
_CONSTRAINT_PATTERNS = (
    r"не\s+более\s+\S+(?:\s+\S+){0,4}",
    r"не\s+менее\s+\S+(?:\s+\S+){0,4}",
    r"не\s+меньше\s+\S+(?:\s+\S+){0,4}",
    r"\bмаксимум\s+\S+(?:\s+\S+){0,3}",
    r"\bминимум\s+\S+(?:\s+\S+){0,3}",
    r"до\s+\d+\s*(?:символов|слов|строк|абзацев|предложений|сцен|секунд)",
    r"не\s+используй\s+\S+(?:\s+\S+){0,4}",
    r"избегай\s+\S+(?:\s+\S+){0,4}",
    r"никаких\s+\S+(?:\s+\S+){0,3}",
    r"\bбез\s+\S+(?:\s+\S+){0,3}",
    r"\bтолько\s+\S+(?:\s+\S+){0,3}",
    r"\bобязательно\s+\S+(?:\s+\S+){0,4}",
    r"должн[аоы]\s+быть\s+\S+(?:\s+\S+){0,4}",
)

_FENCE_RE = re.compile(r"```[^\n]*\n(.*?)```", re.DOTALL)
_CYRILLIC_RE = re.compile(r"[а-яё]", re.IGNORECASE)
_LATIN_WORD_RE = re.compile(r"\b[a-z]{3,}\b", re.IGNORECASE)


def _clip_to_clause(text: str, start: int) -> str:
    """Value = from `start` to the end of the current clause/sentence."""
    rest = text[start:]
    match = _CLAUSE_END.search(rest)
    value = rest[: match.start()] if match else rest
    return " ".join(value.split())


def _norm_language(raw: str) -> str:
    low = raw.strip().lower()
    if low.startswith("русск") or low == "по-русски":
        return "русский"
    if low.startswith("английск") or low == "по-английски":
        return "английский"
    return low


class RuleIntentAnalyzer:
    """Deterministic, offline, marker-based intent analyzer.

    kind="rule": the preparation state records that this analysis is by
    rules. It only extracts text the request literally contains; the single
    proposed assumption (output language) is explicitly labeled.
    """

    kind = "rule"

    def analyze(self, request: str) -> IntentAnalysis:
        if not isinstance(request, str) or not request.strip():
            raise AnalysisError("Пустой запрос: анализировать нечего")
        text = request
        sentences = [s.strip() for s in _SENTENCE_SPLIT.split(text) if s.strip()]

        goal = self._extract_goal(text, sentences)
        audience = self._extract_marker(text, TaskField.AUDIENCE)
        output_format = self._extract_marker(text, TaskField.OUTPUT_FORMAT)
        if output_format is None:
            output_format = self._extract_format_noun(sentences)
        output_language = self._extract_marker(
            text, TaskField.OUTPUT_LANGUAGE, normalizer=_norm_language
        )
        target_model = self._extract_marker(text, TaskField.TARGET_MODEL)
        source_data = self._extract_source_data(text)
        constraints = self._extract_constraints(text)
        evaluation = self._extract_all(text, TaskField.EVALUATION_CRITERIA)
        assumptions = self._language_assumption(text, output_language)

        return IntentAnalysis(
            goal=goal,
            audience=audience,
            output_format=output_format,
            output_language=output_language,
            target_model=target_model,
            source_data=source_data,
            constraints=constraints,
            evaluation_criteria=evaluation,
            assumptions=assumptions,
        )

    # -- individual extractors ---------------------------------------------

    def _extract_goal(self, text: str, sentences: Sequence[str]) -> Optional[Extracted]:
        by_marker = self._extract_marker(text, TaskField.GOAL)
        if by_marker is not None:
            return by_marker
        starter_re = re.compile(
            r"^(?:" + "|".join(_GOAL_STARTERS) + r")\b", re.IGNORECASE
        )
        for sentence in sentences:
            if starter_re.search(sentence):
                return Extracted(
                    value=" ".join(sentence.split()),
                    evidence=sentence,
                    from_user_text=True,
                )
        return None

    def _extract_marker(
        self, text: str, field: TaskField, normalizer=None
    ) -> Optional[Extracted]:
        for marker_field, pattern in _MARKER_PATTERNS:
            if marker_field is not field:
                continue
            match = re.search(pattern, text, re.IGNORECASE)
            if match is None:
                continue
            raw = match.group("v")
            value = _clip_to_clause(raw, 0) if raw else ""
            if not value:
                continue
            if normalizer is not None:
                value = normalizer(value)
            return Extracted(
                value=value, evidence=match.group(0).strip(), from_user_text=True
            )
        return None

    def _extract_all(self, text: str, field: TaskField) -> tuple[Extracted, ...]:
        found: list[Extracted] = []
        for marker_field, pattern in _MARKER_PATTERNS:
            if marker_field is not field:
                continue
            for match in re.finditer(pattern, text, re.IGNORECASE):
                raw = match.group("v")
                value = _clip_to_clause(raw, 0) if raw else ""
                if value:
                    found.append(
                        Extracted(
                            value=value, evidence=match.group(0).strip(),
                            from_user_text=True,
                        )
                    )
        return tuple(found)

    def _extract_format_noun(self, sentences: Sequence[str]) -> Optional[Extracted]:
        noun_re = re.compile(r"\b(?:" + "|".join(_FORMAT_NOUNS) + r")", re.IGNORECASE)
        for sentence in sentences:
            match = noun_re.search(sentence)
            if match is None:
                continue
            phrase = _clip_to_clause(sentence, match.start()).strip()
            # Short noun phrase ("пост для Telegram-канала"), never a whole
            # long sentence — that would smuggle in non-format content.
            if len(phrase) <= 80:
                return Extracted(
                    value=phrase, evidence=match.group(0), from_user_text=True
                )
        return None

    def _extract_source_data(self, text: str) -> tuple[Extracted, ...]:
        found = list(self._extract_all(text, TaskField.SOURCE_DATA))
        for fence in _FENCE_RE.finditer(text):
            code = fence.group(1).strip()
            if code:
                first_line = code.splitlines()[0][:60]
                found.append(
                    Extracted(
                        value=code,
                        evidence=f"код в запросе: {first_line}…",
                        from_user_text=True,
                    )
                )
        return tuple(found)

    def _extract_constraints(self, text: str) -> tuple[Extracted, ...]:
        found: list[Extracted] = []
        seen: set[str] = set()
        for pattern in _CONSTRAINT_PATTERNS:
            for match in re.finditer(pattern, text, re.IGNORECASE):
                value = _clip_to_clause(text, match.start())
                if not value or value.lower() in seen:
                    continue
                seen.add(value.lower())
                found.append(
                    Extracted(value=value, evidence=match.group(0), from_user_text=True)
                )
        return tuple(found)

    def _language_assumption(
        self, text: str, extracted_language: Optional[Extracted]
    ) -> tuple[Assumption, ...]:
        """Propose the output language as a LABELED assumption (never a fact)."""
        if extracted_language is not None:
            return ()
        if _CYRILLIC_RE.search(text):
            lang = "русский"
            reason = "запрос написан по-русски; язык результата явно не указан"
        elif _LATIN_WORD_RE.search(text):
            lang = "английский"
            reason = "запрос написан по-английски; язык результата явно не указан"
        else:
            return ()
        return (
            Assumption(
                field=TaskField.OUTPUT_LANGUAGE,
                value=lang,
                inferred_by="rule",
                reason=reason,
            ),
        )


# ---------------------------------------------------------------------------
# Provider-backed analyzer (explicit injection, no hidden cloud calls)
# ---------------------------------------------------------------------------

_ANALYZER_PROMPT = """Ты — анализатор задач для студии промпт-инжиниринга.
Извлеки из запроса пользователя ТОЛЬКО то, что в нём явно сказано.
Ничего не придумывай: если сведений нет — верни null или пустой список.
Ответь СТРОГО одним JSON-объектом без пояснений, по схеме:
{
  "goal": "string | null",
  "audience": "string | null",
  "output_format": "string | null",
  "output_language": "string | null",
  "target_model": "string | null",
  "source_data": ["string", ...],
  "constraints": ["string", ...],
  "evaluation_criteria": ["string", ...]
}
Запрос пользователя:
"""


def _strip_code_fences(text: str) -> str:
    match = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    return match.group(1) if match else text


def _parse_string_or_none(data: dict, key: str) -> Optional[Extracted]:
    value = data.get(key)
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise AnalysisError(
            f"Модельный анализатор вернул некорректное значение для '{key}'"
        )
    return Extracted(value=" ".join(value.split()), from_user_text=False)


def _parse_string_list(data: dict, key: str) -> tuple[Extracted, ...]:
    value = data.get(key)
    if value is None:
        return ()
    if not isinstance(value, list) or not all(
        isinstance(v, str) and v.strip() for v in value
    ):
        raise AnalysisError(
            f"Модельный анализатор вернул некорректный список для '{key}'"
        )
    return tuple(
        Extracted(value=" ".join(v.split()), from_user_text=False) for v in value
    )


class ProviderTaskAnalyzer:
    """TaskAnalyzer backed by an EXISTING provider-like object.

    The provider is injected by the CALLER (e.g. built via the Provider
    Manager with its budgets and secrets); this class never creates
    connections and performs exactly one chat call per analyze(). The
    provider answer must be strict JSON; anything else raises AnalysisError.
    Model-extracted values are labeled from_user_text=False — the service
    stores them as assumptions, not user facts.
    """

    def __init__(self, provider, *, label: str = ""):
        self._provider = provider
        self.kind = f"provider:{label}" if label else "provider"

    def analyze(self, request: str) -> IntentAnalysis:
        messages = [
            {"role": "user", "content": _ANALYZER_PROMPT + request},
        ]
        try:
            answer = self._provider.chat(messages)  # exactly one call
        except AnalysisError:
            raise
        except Exception as exc:
            # Provider failures (auth, budget, network...) surface as
            # AnalysisError: the analyzer contract keeps the service simple,
            # and provider errors are already sanitized by the provider layer.
            raise AnalysisError(f"Модельный анализатор недоступен: {exc}") from None
        if not isinstance(answer, str) or not answer.strip():
            raise AnalysisError("Модельный анализатор вернул пустой ответ")
        payload = _strip_code_fences(answer)
        try:
            data = json.loads(payload)
        except (json.JSONDecodeError, ValueError) as exc:
            raise AnalysisError(
                "Модельный анализатор вернул ответ не в формате JSON"
            ) from None
        if not isinstance(data, dict):
            raise AnalysisError(
                "Модельный анализатор вернул не JSON-объект"
            )
        return IntentAnalysis(
            goal=_parse_string_or_none(data, "goal"),
            audience=_parse_string_or_none(data, "audience"),
            output_format=_parse_string_or_none(data, "output_format"),
            output_language=_parse_string_or_none(data, "output_language"),
            target_model=_parse_string_or_none(data, "target_model"),
            source_data=_parse_string_list(data, "source_data"),
            constraints=_parse_string_list(data, "constraints"),
            evaluation_criteria=_parse_string_list(data, "evaluation_criteria"),
        )
