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
  provider with strict JSON answers, validated. Quality modes:
  * ``quality="pro"`` (default): TWO passes on the SAME provider instance
    — pass 1 builds a ready prompt by PICCO (Persona, Instructions,
    Context, Constraints, Output) with task-specific Self-Discover
    reasoning techniques baked into the steps; pass 2 is a hard
    Critique & Refine review of the draft (PromptWizard-style). Both
    calls go through the provider's own preflight/CostTracker. If pass 2
    fails (provider error / empty / bad JSON) the honest draft of pass 1
    is returned with ``passes_executed=1`` and a Russian warning — never
    a silent template fallback. Budget errors (BudgetExceededError) are
    never swallowed.
  * ``quality="fast"``: exactly ONE chat call (pass 1 only).
  * Improvement (``improve=True`` or ``base_prompt_text``) is ALWAYS one
    pass (ACE-style point deltas: keep strong details, don't rewrite from
    scratch, honour ``improve_note``).
  Budgets are enforced by the provider itself; no provider is ever
  constructed inside this module (no hidden cloud calls).
- The offline methods ("template", "demo") REFUSE a not-ready task
  (PromptNotReadyError) unless allow_not_ready=True; the result is then
  marked ready=False with Russian warnings.
- The model method ("provider") works from the raw user text and does NOT
  require a fully interrogated TaskSpec: it returns an honest ready flag
  plus warnings instead of refusing.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Optional

from ..task.classify import TaskClassification
from ..task.spec import TaskField, TaskSpec
from ..types import BudgetExceededError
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
    # Model passes actually completed (0 for offline templates, 1 for fast
    # or for an improve pass, 2 for a successful pro draft+critique run).
    passes_executed: int = 1
    # Short critic summary of pass 2 (pro only, optional; never mixed into
    # prompt_text).
    critique_summary: Optional[str] = None


#: Second-pass failure warning (Russian, honest, shown in the UI).
SECOND_PASS_FAILED_WARNING = (
    "Вторая стадия самокритики не удалась — показан промпт первого прохода"
)

#: Allowed prompt quality modes.
QUALITY_MODES = ("pro", "fast")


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

    def __init__(
        self, *, provider: Any = None, method: str = "template",
        quality: str = "pro",
    ):
        if not isinstance(method, str) or not method.strip():
            raise ValueError("method must be a non-empty string")
        if quality not in QUALITY_MODES:
            raise ValueError(
                f"Неизвестное качество генерации: {quality!r}. "
                "Доступны: 'pro' (черновик + самокритика) и 'fast' (1 проход)."
            )
        self._provider = provider
        self._method = method.strip()
        self._quality = quality

    # -- public API ---------------------------------------------------------

    def generate(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        *,
        allow_not_ready: bool = False,
        base_prompt_text: Optional[str] = None,
        improve: bool = False,
        improve_note: Optional[str] = None,
    ) -> GeneratedPrompt:
        """Generate the seed prompt for a prepared task.

        Readiness gate: a not-ready task is refused with PromptNotReadyError
        ONLY for the offline methods ("template"/"demo") unless
        allow_not_ready=True. The model method ("provider") does NOT require
        an interrogated, fully filled TaskSpec: it works from the raw user
        text and reports the honest ready flag plus warnings instead.

        ``base_prompt_text`` / ``improve`` / ``improve_note`` are optional
        improvement context for the model method: the current prompt is sent
        as the base and the model is asked to make it stronger; the caller
        stores the result as a NEW version (nothing is overwritten here).
        """
        problems = readiness_problems(spec, classification)
        ready = not problems
        method = self._method
        is_provider = method == "provider" or method.startswith("provider:")
        if not is_provider and not ready and not allow_not_ready:
            raise PromptNotReadyError(
                "Задача не готова к генерации промпта: " + "; ".join(problems) + "."
            )

        if method in ("template", "demo"):
            return self._generate_from_templates(spec, classification, method, ready, problems)
        # quality is ignored for the offline template; model path honours it.
        if is_provider:
            return self._generate_with_provider(
                spec, classification, ready, problems,
                base_prompt_text=base_prompt_text,
                improve=improve,
                improve_note=improve_note,
            )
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
            passes_executed=0,
        )

    # -- provider (model) generation ------------------------------------------

    def _generate_with_provider(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        ready: bool,
        problems: tuple[str, ...],
        *,
        base_prompt_text: Optional[str] = None,
        improve: bool = False,
        improve_note: Optional[str] = None,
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
        base_text = (base_prompt_text or "").strip()
        is_improve = bool(improve or base_text)
        message = self._build_provider_request(
            spec, classification, kinds, ready, problems,
            base_prompt_text=base_prompt_text,
            improve=improve,
            improve_note=improve_note,
        )
        messages = [{"role": "user", "content": message}]
        try:
            # Pass 1; budgets/limits belong to the provider (preflight).
            # Budget errors (including UnknownCostError, a subclass) must
            # reach the API as HTTP 400, never be wrapped into a 502.
            answer = self._provider.chat(messages)
        except BudgetExceededError:
            raise
        except Exception as exc:
            raise GenerationError(
                f"Модельная генерация промпта не удалась: {exc}"
            ) from None
        if not isinstance(answer, str) or not answer.strip():
            raise GenerationError("Модель вернула пустой ответ вместо промпта")

        payload = self._parse_provider_answer(answer)
        parts, warnings = self._parts_from_payload(payload, kinds)
        passes_executed = 1
        critique_summary: Optional[str] = None
        # Pass 2 (Critique & Refine) only for the pro quality of a NEW prompt:
        # improvement stays ONE pass regardless of quality.
        if self._quality == "pro" and not is_improve:
            draft_text = self._join_parts(parts)
            try:
                critique_message = self._build_critique_request(
                    spec, classification, kinds, ready, problems,
                    draft_text=draft_text,
                )
                second_answer = self._provider.chat(
                    [{"role": "user", "content": critique_message}]
                )
                if not isinstance(second_answer, str) or not second_answer.strip():
                    raise GenerationError(
                        "Модель вернула пустой ответ на стадии самокритики"
                    )
                final_payload = self._parse_provider_answer(second_answer)
                final_parts, final_warnings = self._parts_from_payload(
                    final_payload, kinds
                )
                parts = final_parts
                warnings = final_warnings
                passes_executed = 2
                raw_summary = final_payload.get("critique_summary")
                if isinstance(raw_summary, str) and raw_summary.strip():
                    critique_summary = raw_summary.strip()
            except BudgetExceededError:
                # Never bypass the budget: propagate to the caller as-is.
                raise
            except Exception:
                # Honest fallback: keep the valid draft of pass 1.
                warnings = list(warnings) + [SECOND_PASS_FAILED_WARNING]
                passes_executed = 1
                critique_summary = None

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
            passes_executed=passes_executed,
            critique_summary=critique_summary,
        )

    @staticmethod
    def _context_lines(
        spec: TaskSpec,
        kinds: tuple[str, ...],
        ready: bool,
        problems: tuple[str, ...],
    ) -> list[str]:
        """Shared task context lines: artifact kinds + all raw fields."""
        kind_titles = ", ".join(f"{k} ({tpl.artifact_title_ru(k)})" for k in kinds)
        lines = [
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
            lines.append(
                "ВНИМАНИЕ: задача не готова: " + "; ".join(problems) + ". "
                "Всё равно напиши полноценный готовый промпт по сырому тексту, "
                "недостающее реши сам и перечисли допущения в assumptions; "
                "данные не выдумывай."
            )
        return lines

    def _build_provider_request(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        kinds: tuple[str, ...],
        ready: bool,
        problems: tuple[str, ...],
        *,
        base_prompt_text: Optional[str] = None,
        improve: bool = False,
        improve_note: Optional[str] = None,
    ) -> str:
        """Russian request for pass 1 (PICCO + Self-Discover) with a strict
        JSON answer schema; improvement uses ACE point deltas.

        Model-first semantics: even a short/incomplete raw request must yield
        a complete, concrete, ready-to-use prompt. The model decides the
        audience/tone/format/length itself, asks the user NO questions, and
        keeps every assumption it made in the separate ``assumptions`` field
        instead of inventing missing facts as settled.
        """
        lines = [
            "Ты — опытный промпт-инженер. По сырому тексту пользователя ты пишешь "
            "один готовый, конкретный и сильный промпт, который можно сразу "
            "скопировать и использовать без доработки.",
            "",
            "Метод работы — PICCO + Self-Discover:",
            "1) Построй промпт по пяти блокам PICCO:",
            "   • Persona — точная роль модели и её профессиональный контекст;",
            "   • Instructions — понятная последовательность шагов и алгоритм работы "
            "с методами рассуждения, специфичными для этой задачи;",
            "   • Context — всё, что известно из сырья: факты, инструменты/API/данные, "
            "которые назвал пользователь, и явная пометка, что делать, если "
            "информации нет;",
            "   • Constraints — запреты на выдумывание, границы, краевые случаи, "
            "правила дедупликации и проверок по теме задачи;",
            "   • Output — конкретный формат результата, структура и критерии "
            "самопроверки перед выдачей.",
            "2) Self-Discover — внутри себя подбери 3–5 приёмов мышления, подходящих "
            "именно этой задаче (например: для интеграций/API — проверка пагинации, "
            "дедупликация по стабильному ID, обработка отсутствующих полей; для "
            "текстов — аудитория, тон, структура удержания, призыв к действию; для "
            "кода — граничные случаи, инварианты, тест-кейсы), и зашей их в "
            "конкретные шаги промпта. Внутренние рассуждения о выборе приёмов "
            "пользователю не показывай и в prompt_text их не вставляй.",
            "",
            "Правила:",
            "1. Не задавай пользователю вопросов и не проси уточнений: если данных "
            "мало, прими разумные решения сам (аудитория, тон, формат, длина, "
            "структура) и опирайся на них в тексте промпта.",
            "2. Это должен быть цельный текст промпта: роль/задача, что именно "
            "сделать, для кого, требования к результату и формату, ограничения, "
            "критерии качества. Никакой шаблонной воды, общих фраз и рассуждений "
            "о том, что такое промпт.",
            "3. Факты из сырья пользователя сохраняй буквально. Не выдумывай "
            "конкретные цифры, имена, источники и события, которых нет во входе, "
            "как свершившиеся; всё, что ты домыслил от себя, кратко перечисли "
            "в поле 'assumptions'.",
            "4. Промпт должен давать сильный результат с первого раза: конкретные "
            "шаги или разделы, явные требования и объём, а не отговорки.",
            "5. Язык промпта — язык задачи (по умолчанию русский).",
            "",
            "Верни СТРОГО JSON-объект без markdown-обёртки, по схеме:",
            '{"prompt_text": "строка", "parts": '
            '[{"artifact_kind": "строка", "title": "строка", "text": "строка"}], '
            '"warnings": ["строка"], "assumptions": ["строка"]}',
            "Требования к JSON: только JSON; в parts — по одному элементу на каждый "
            "запрошенный вид артефакта; prompt_text — склейка всех частей; "
            "assumptions — список кратких допущений модели (может быть пустым).",
            "",
        ]
        lines.extend(self._context_lines(spec, kinds, ready, problems))
        base_text = (base_prompt_text or "").strip()
        if improve or base_text:
            lines.append("")
            lines.append(
                "Улучшение по принципу ACE — точечные дельты, НЕ переписывай хороший "
                "промпт с нуля:"
            )
            lines.extend([
                "• Сохраняй работающие части и конкретные детали — названия инструментов, "
                "идентификаторы и поля, правила обработки данных и ограничения, "
                "порядок шагов, числовые параметры и лимиты — дословно или с "
                "минимальной правкой.",
                "• Вноси только целевые точечные усиления: выполни пожелание "
                "пользователя, устрани конкретные пробелы и добавь недостающие "
                "проверки; не превращай промпт в короткую общую болванку.",
            ])
            if base_text:
                lines.extend([
                    "Улучши текущий промпт ниже: возьми его за основу, сохрани его "
                    "требования и детали и сделай заметно сильнее — точнее, конкретнее "
                    "и полнее, без шаблонной воды.",
                    "Текущий промпт:",
                    "<<<",
                    base_text,
                    ">>>",
                ])
            else:
                lines.append(
                    "Улучши промпт по сырому запросу: сделай его заметно сильнее, "
                    "точнее и конкретнее."
                )
            note = (improve_note or "").strip()
            if note:
                lines.append("Пожелание пользователя к улучшению: " + note)
        return "\n".join(lines)

    def _build_critique_request(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        kinds: tuple[str, ...],
        ready: bool,
        problems: tuple[str, ...],
        *,
        draft_text: str,
    ) -> str:
        """Pass 2 (PromptWizard-style Critique & Refine) request.

        Carries the raw user source AND the full draft of pass 1, asks for a
        hard review along explicit axes and a reworked final prompt in the
        same strict JSON schema.
        """
        lines = [
            "Ты — требовательный критик-промпт-инженер. Ниже черновик готового "
            "промпта, написанный по сырому запросу пользователя. Жёстко разбери "
            "черновик и верни ПЕРЕРАБОТАННУЮ финальную версию промпта.",
            "",
            "Разбор по осям (найди реальные слабости и исправь их в тексте):",
            "1. Конкретность вместо воды: убери общие фразы, оставь проверяемые "
            "требования и действия.",
            "2. Полнота покрытия сырья: не потеряно ли что-то из фактов, "
            "инструментов, ID/полей, правил и ограничений пользователя.",
            "3. Противоречия: нет ли взаимоисключающих требований и двусмысленностей.",
            "4. Краевые случаи: пустые данные, ошибки, отсутствующие поля, "
            "дубликаты, лимиты, частичный результат.",
            "5. Проверяемые критерии качества ответа: по чему видно, что модель "
            "выполнила задачу правильно.",
            "6. Точность формата вывода: конкретная структура и пример формы "
            "результата, если это уместно.",
            "7. Отсутствие выдумок: не добавляй факты, цифры, имена и события, "
            "которых нет в сырье, как свершившиеся; домысливания — только "
            "в поле 'assumptions'.",
            "",
            "Правила ответа:",
            "• Не задавай пользователю вопросов и не проси уточнений.",
            "• Верни СТРОГО JSON-объект без markdown-обёртки, по схеме: "
            '{"prompt_text": "строка", "parts": '
            '[{"artifact_kind": "строка", "title": "строка", "text": "строка"}], '
            '"warnings": ["строка"], "assumptions": ["строка"], '
            '"critique_summary": "строка"}',
            "• prompt_text — цельный готовый переработанный промпт; НЕ перечисляй "
            "внутри prompt_text слабые места, критику и рассуждения — только сам "
            "промпт. Короткий итог разбора можно вернуть отдельным полем "
            "'critique_summary'.",
            "• В parts — по одному элементу на каждый запрошенный вид артефакта; "
            "prompt_text — склейка всех частей без потери содержимого.",
            "• Язык промпта — язык задачи (по умолчанию русский).",
            "",
        ]
        lines.extend(self._context_lines(spec, kinds, ready, problems))
        lines.extend([
            "",
            "Черновик первого прохода (полный текст, подлежит жёсткой критике "
            "и переработке):",
            "<<<",
            draft_text,
            ">>>",
        ])
        return "\n".join(lines)

    def _parse_provider_answer(self, answer: str) -> dict:
        """Strict validation of the model's JSON answer.

        First tries the answer as-is (after stripping a surrounding code
        fence). Only if that fails, tries the substring from the first '{'
        to the last '}' — models sometimes add a short intro/outro.
        The payload validation itself (dict + non-empty string prompt_text)
        stays unchanged.
        """
        data = None
        try:
            data = json.loads(_strip_code_fences(answer))
        except (json.JSONDecodeError, ValueError):
            cleaned = _strip_code_fences(answer) if isinstance(answer, str) else ""
            start = cleaned.find("{")
            end = cleaned.rfind("}")
            if start != -1 and end > start:
                try:
                    data = json.loads(cleaned[start:end + 1])
                except (json.JSONDecodeError, ValueError):
                    data = None
        if data is None:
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
        raw_assumptions = payload.get("assumptions")
        if isinstance(raw_assumptions, list):
            for item in raw_assumptions:
                if isinstance(item, str) and item.strip():
                    warnings.append("Допущение модели: " + item.strip())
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
