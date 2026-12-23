"""Seed-prompt generator (source prompts, NOT GEPA optimization).

Honesty / naming rules:

- The output of this module is the INITIAL ("исходный (seed)") prompt used
  by later GEPA experiments. It is never called "optimized" and never
  presented as a result of GEPA optimization.
- Default method ("template") is a real DETERMINISTIC generator built on
  Russian templates — no cloud calls, no imitation of a model.
- "demo" renders the same deterministic templates but labels the result
  generation_method="demo" (used by the demo mode).
- "provider:<label>" performs model generation through the INJECTED
  provider: exactly ONE chat call, strict JSON answer, validated; any
  failure (provider error, non-JSON, wrong shape) raises GenerationError.
  Budgets are enforced by the provider itself; no provider is ever
  constructed inside this module (no hidden cloud calls).
- By default generate() REFUSES a not-ready task (PromptNotReadyError).
  The explicit bypass allow_not_ready=True is a documented user decision;
  the result is then marked ready=False with Russian warnings.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Optional

from ..task.classify import TaskClassification
from ..task.spec import TaskField, TaskSpec
from . import templates as tpl

__all__ = [
    "ASSUMPTION_MARKER",
    "GeneratedPart",
    "GeneratedPrompt",
    "GenerationError",
    "PromptGenerator",
    "PromptNotReadyError",
    "readiness_problems",
]


class PromptNotReadyError(ValueError):
    """The task is not ready for prompt generation (Russian message)."""


class GenerationError(RuntimeError):
    """Model-based generation failed (Russian, sanitized message)."""


@dataclass(frozen=True)
class GeneratedPart:
    """One rendered artifact (part of a generated prompt)."""

    artifact_kind: str   # from classification.artifacts (text_prompt, system_prompt, ...)
    title: str           # Russian
    text: str


@dataclass(frozen=True)
class GeneratedPrompt:
    """Result of seed-prompt generation."""

    prompt_text: str        # main artifact; multi-artifact -> joined parts with titles
    parts: tuple[GeneratedPart, ...]
    goal: Optional[str]
    constraints: tuple[str, ...]
    output_format: Optional[str]
    output_language: Optional[str]
    used_facts: tuple[str, ...]                     # TaskField names used as user facts
    used_assumptions: tuple[tuple[str, str], ...]   # (field, value), explicitly labeled
    warnings: tuple[str, ...]                       # Russian warnings about missing data
    generation_method: str                          # "template" | "demo" | "provider:<label>"
    ready: bool


#: Task fields the templates may embed (order defines report order).
_RENDERED_FIELDS: tuple[TaskField, ...] = (
    TaskField.GOAL,
    TaskField.AUDIENCE,
    TaskField.SOURCE_DATA,
    TaskField.CONSTRAINTS,
    TaskField.OUTPUT_FORMAT,
    TaskField.OUTPUT_LANGUAGE,
    TaskField.TARGET_MODEL,
)


def readiness_problems(spec: TaskSpec, classification: Optional[TaskClassification]) -> tuple[str, ...]:
    """Russian reasons why the task is not ready; empty tuple = ready.

    Mirrors TaskPreparationService readiness semantics: a required field
    counts only when it holds a USER FACT; analyzer assumptions, declined
    and missing fields block; the category must be resolved.
    """
    if classification is None:
        return ("анализ задачи не выполнен (классификация отсутствует)",)
    problems: list[str] = []
    if classification.is_ambiguous:
        between = ", ".join(classification.ambiguity_between) or classification.primary
        problems.append(f"категория задачи неоднозначна ({between}) — нужно выбрать одну")
    elif classification.primary == "unknown":
        problems.append("категория задачи не определена — уточните запрос")
    for field in classification.required_fields:
        if spec.is_user_confirmed(field):
            continue
        if spec.is_declined(field):
            problems.append(f"обязательное поле «{field.value}» отклонено пользователем")
        elif spec.has_value(field):
            problems.append(
                f"обязательное поле «{field.value}» содержит только предположение "
                "анализатора — нужно подтверждение пользователя"
            )
        else:
            problems.append(f"обязательное поле «{field.value}» не заполнено")
    return tuple(problems)


def _strip_code_fences(text: str) -> str:
    """Remove a surrounding markdown code fence from a model answer."""
    stripped = text.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped)
    return stripped.strip()


def _provider_label(provider: Any) -> str:
    """Derive an honest label for the injected provider."""
    config = getattr(provider, "config", None)
    name = getattr(config, "name", None) or getattr(provider, "name", None)
    label = str(name).strip() if name else ""
    return label or "provider"


class PromptGenerator:
    """Generates the initial (seed) prompt for a prepared task.

    The provider (for method="provider:<label>") must be injected by the
    caller — anything with .chat(messages, ...) -> str, e.g. a BaseProvider
    built by the Provider Manager. This class never creates connections.
    """

    def __init__(self, *, provider: Any = None, method: str = "template"):
        if not isinstance(method, str) or not method.strip():
            raise ValueError("method must be a non-empty string")
        self._provider = provider
        self._method = method.strip()

    # -- public API ---------------------------------------------------------

    def generate(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        *,
        allow_not_ready: bool = False,
    ) -> GeneratedPrompt:
        """Generate the seed prompt for a prepared task.

        Raises PromptNotReadyError when the task is not ready (unless
        allow_not_ready=True). Model generation failures raise
        GenerationError with a Russian, sanitized message.
        """
        problems = readiness_problems(spec, classification)
        ready = not problems
        if not ready and not allow_not_ready:
            raise PromptNotReadyError(
                "Задача не готова к генерации промпта: " + "; ".join(problems) + "."
            )

        method = self._method
        if method in ("template", "demo"):
            return self._generate_from_templates(spec, classification, method, ready, problems)
        if method == "provider" or method.startswith("provider:"):
            return self._generate_with_provider(spec, classification, ready, problems)
        raise ValueError(
            f"Неизвестный метод генерации: {method!r}. "
            "Доступны: 'template', 'demo', 'provider' или 'provider:<метка>'."
        )

    # -- template / demo ------------------------------------------------------

    def _generate_from_templates(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        method: str,
        ready: bool,
        problems: tuple[str, ...],
    ) -> GeneratedPrompt:
        kinds = self._artifact_kinds(classification)
        parts: list[GeneratedPart] = []
        warnings: list[str] = list(problems)
        for kind in kinds:
            text, supported = tpl.render_artifact(spec, kind)
            title = tpl.artifact_title_ru(kind)
            if not supported:
                warnings.append(
                    f"Артефакт «{title}» не поддерживается генератором исходных промптов — "
                    "добавлен честный пояснительный раздел вместо промпта."
                )
                title = f"{title} (не поддерживается)"
            parts.append(GeneratedPart(artifact_kind=kind, title=title, text=text))

        used_facts, used_assumptions, data_warnings = self._field_provenance(spec)
        warnings.extend(data_warnings)

        return GeneratedPrompt(
            prompt_text=self._join_parts(parts),
            parts=tuple(parts),
            goal=self._single(spec, TaskField.GOAL),
            constraints=self._as_strings(spec, TaskField.CONSTRAINTS),
            output_format=self._single(spec, TaskField.OUTPUT_FORMAT),
            output_language=self._single(spec, TaskField.OUTPUT_LANGUAGE),
            used_facts=used_facts,
            used_assumptions=used_assumptions,
            warnings=tuple(warnings),
            generation_method=method,
            ready=ready,
        )

    # -- provider (model) generation ------------------------------------------

    def _generate_with_provider(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        ready: bool,
        problems: tuple[str, ...],
    ) -> GeneratedPrompt:
        if self._provider is None:
            raise GenerationError(
                "Метод 'provider' требует внедрённого провайдера, но провайдер не передан. "
                "Подключите ИИ-провайдера или используйте шаблонную генерацию."
            )
        label = (
            self._method.split(":", 1)[1].strip()
            if ":" in self._method
            else _provider_label(self._provider)
        )
        kinds = self._artifact_kinds(classification)
        message = self._build_provider_request(spec, classification, kinds, ready, problems)
        messages = [{"role": "user", "content": message}]
        try:
            # Exactly one chat call; budgets/limits belong to the provider.
            answer = self._provider.chat(messages)
        except Exception as exc:
            raise GenerationError(
                f"Модельная генерация промпта не удалась: {exc}"
            ) from None
        if not isinstance(answer, str) or not answer.strip():
            raise GenerationError("Модель вернула пустой ответ вместо промпта")

        payload = self._parse_provider_answer(answer)
        parts, warnings = self._parts_from_payload(payload, kinds)
        used_facts, used_assumptions, data_warnings = self._field_provenance(spec)
        warnings.extend(data_warnings)

        return GeneratedPrompt(
            prompt_text=self._join_parts(parts),
            parts=tuple(parts),
            goal=self._single(spec, TaskField.GOAL),
            constraints=self._as_strings(spec, TaskField.CONSTRAINTS),
            output_format=self._single(spec, TaskField.OUTPUT_FORMAT),
            output_language=self._single(spec, TaskField.OUTPUT_LANGUAGE),
            used_facts=used_facts,
            used_assumptions=used_assumptions,
            warnings=tuple(warnings),
            generation_method=f"provider:{label}",
            ready=ready,
        )

    def _build_provider_request(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        kinds: tuple[str, ...],
        ready: bool,
        problems: tuple[str, ...],
    ) -> str:
        """One-shot Russian request with a strict JSON answer schema."""
        kind_titles = ", ".join(f"{k} ({tpl.artifact_title_ru(k)})" for k in kinds)
        lines = [
            "Ты — генератор исходных (seed) промптов для русскоязычной студии промптов.",
            "Сгенерируй исходный промпт для задачи ниже.",
            "Верни СТРОГО JSON-объект без markdown-обёртки, по схеме:",
            '{"prompt_text": "строка", "parts": '
            '[{"artifact_kind": "строка", "title": "строка", "text": "строка"}], '
            '"warnings": ["строка"]}',
            "Требования: только JSON; тексты на русском; в parts — по одному элементу "
            "на каждый запрошенный вид артефакта; prompt_text — склейка всех частей.",
            "",
            f"Запрошенные виды артефактов: {kind_titles}",
            f"Исходный запрос пользователя: {spec.raw_request}",
        ]
        values = (
            (TaskField.GOAL, "Цель"),
            (TaskField.AUDIENCE, "Аудитория"),
            (TaskField.SOURCE_DATA, "Исходные данные"),
            (TaskField.CONSTRAINTS, "Ограничения"),
            (TaskField.OUTPUT_FORMAT, "Формат результата"),
            (TaskField.OUTPUT_LANGUAGE, "Язык результата"),
            (TaskField.TARGET_MODEL, "Целевая модель"),
        )
        for field, title in values:
            value = spec.value(field)
            if value is None:
                lines.append(f"{title}: не указано")
                continue
            items = value if isinstance(value, tuple) else (value,)
            marked = tpl.is_assumption(spec, field)
            rendered = "; ".join(tpl.mark_value(item, marked) for item in items)
            lines.append(f"{title}: {rendered}")
        if spec.declined_fields:
            declined = ", ".join(sorted(f.value for f in spec.declined_fields))
            lines.append(f"Отклонено пользователем (не выдумывать): {declined}")
        if not ready:
            lines.append("ВНИМАНИЕ: задача не готова: " + "; ".join(problems) + ". "
                         "Отрази это в warnings, данные не выдумывай.")
        return "\n".join(lines)

    def _parse_provider_answer(self, answer: str) -> dict:
        """Strict validation of the model's JSON answer."""
        try:
            data = json.loads(_strip_code_fences(answer))
        except (json.JSONDecodeError, ValueError):
            raise GenerationError(
                "Модель вернула ответ не в формате JSON (ожидался строгий JSON-объект)"
            ) from None
        if not isinstance(data, dict):
            raise GenerationError("Модель вернула не JSON-объект")
        prompt_text = data.get("prompt_text")
        if not isinstance(prompt_text, str) or not prompt_text.strip():
            raise GenerationError(
                "В ответе модели отсутствует непустое поле 'prompt_text'"
            )
        return data

    def _parts_from_payload(
        self, payload: dict, kinds: tuple[str, ...]
    ) -> tuple[tuple[GeneratedPart, ...], list[str]]:
        """Build parts from the model's JSON; malformed parts are rejected."""
        warnings = [
            w for w in payload.get("warnings", [])
            if isinstance(w, str) and w.strip()
        ]
        raw_parts = payload.get("parts")
        parts: list[GeneratedPart] = []
        if isinstance(raw_parts, list):
            for item in raw_parts:
                if not isinstance(item, dict):
                    raise GenerationError("Элемент 'parts' в ответе модели не является объектом")
                kind = item.get("artifact_kind")
                title = item.get("title")
                text = item.get("text")
                if (
                    not isinstance(kind, str) or not kind.strip()
                    or not isinstance(title, str) or not title.strip()
                    or not isinstance(text, str) or not text.strip()
                ):
                    raise GenerationError(
                        "Ответ модели содержит некорректный элемент 'parts' "
                        "(ожидались непустые строки artifact_kind, title, text)"
                    )
                parts.append(GeneratedPart(artifact_kind=kind, title=title, text=text))
        if not parts:
            # No usable parts: fall back to the single prompt_text.
            fallback_kind = kinds[0] if kinds else "text_prompt"
            parts = [
                GeneratedPart(
                    artifact_kind=fallback_kind,
                    title="Промпт, сгенерированный моделью",
                    text=str(payload["prompt_text"]),
                )
            ]
        return tuple(parts), warnings

    # -- shared helpers -------------------------------------------------------

    @staticmethod
    def _artifact_kinds(classification: Optional[TaskClassification]) -> tuple[str, ...]:
        """Artifact kinds to render; unknown category falls back to text_prompt."""
        if classification is None:
            return ("text_prompt",)
        kinds: list[str] = []
        for kind in classification.artifacts:
            if kind not in kinds:
                kinds.append(kind)
        if not kinds:
            kinds = ["text_prompt"]
        return tuple(kinds)

    @staticmethod
    def _join_parts(parts: tuple[GeneratedPart, ...]) -> str:
        """Main artifact text: single part as-is; multi-artifact joined with titles."""
        if len(parts) == 1:
            return parts[0].text
        blocks = [f"# {part.title}\n\n{part.text}" for part in parts]
        return "\n\n---\n\n".join(blocks)

    @staticmethod
    def _single(spec: TaskSpec, field: TaskField) -> Optional[str]:
        value = spec.value(field)
        if value is None:
            return None
        if isinstance(value, tuple):
            return " ".join(value)
        return value

    @staticmethod
    def _as_strings(spec: TaskSpec, field: TaskField) -> tuple[str, ...]:
        value = spec.value(field)
        if value is None:
            return ()
        if isinstance(value, str):
            return (value,)
        return tuple(value)

    @staticmethod
    def _field_provenance(
        spec: TaskSpec,
    ) -> tuple[tuple[str, ...], tuple[tuple[str, str], ...], list[str]]:
        """Which fields were used, as user facts vs labeled assumptions."""
        used_facts: list[str] = []
        used_assumptions: list[tuple[str, str]] = []
        warnings: list[str] = []
        for field in _RENDERED_FIELDS:
            if spec.is_declined(field):
                warnings.append(
                    f"Поле «{field.value}» отклонено пользователем — в промпт не включено."
                )
                continue
            value = spec.value(field)
            if value is None:
                continue
            items = value if isinstance(value, tuple) else (value,)
            if spec.is_user_confirmed(field):
                used_facts.append(field.value)
            else:
                for item in items:
                    used_assumptions.append((field.value, item))
                warnings.append(
                    f"Поле «{field.value}» взято из предположения анализатора — "
                    "подтвердите его значение."
                )
        return tuple(used_facts), tuple(used_assumptions), warnings
