"""Template-based chain decomposition (workstream B, contract §B).

template_decompose(spec, classification) builds a chain from FIXED Russian
templates — a TEMPLATE decomposition, НЕ модельный анализ:

- no network calls, no provider objects, no model output anywhere;
- for textual/marketing categories the REFERENCE template is used:
  бриф → структура материала → черновик → проверка требований;
- for every other category (media, unknown, ...) a generic 3-step template:
  подготовка → основной материал → проверка результата;
- the chain is ALWAYS marked origin="template" (honest provenance), and
  never presented as model analysis or GEPA optimization.

The task's actual requirement values (goal, constraints, format, language)
are BAKED into the step prompts at decomposition time from the prepared
TaskSpec — so every later step sees them without extra references.
"""

from __future__ import annotations

from typing import Any, Optional

from ..task.spec import TaskField
from .model import (
    INPUT_MODE_FROM_STEP,
    INPUT_MODE_TASK_FIELDS,
    ORIGIN_TEMPLATE,
    Chain,
    ChainStep,
    new_chain_id,
)

__all__ = ["template_decompose", "TEXT_MATERIAL_CATEGORIES"]

#: Categories whose artifact is TEXTUAL material (copy, docs, code, prompts):
#: they get the reference 4-step template. Everything else (media
#: generation/processing, unknown) gets the generic 3-step template.
TEXT_MATERIAL_CATEGORIES: frozenset[str] = frozenset({
    "text_prompt",
    "marketing",
    "website",
    "seo",
    "geo",
    "presentations",
    "research",
    "analytics",
    "agent_system_prompt",
    "skill_md",
    "prompt_chain",
    "prompt_optimization",
    "storyboard",
    "reference_analysis",
    "programming",
})


def _spec_value_text(spec: Any, field: TaskField, fallback: str) -> str:
    """One spec field as text: str as-is, tuple joined with newlines."""
    value = spec.value(field) if spec is not None else None
    if value is None:
        return fallback
    if isinstance(value, tuple):
        joined = "\n".join(str(item) for item in value).strip()
        return joined or fallback
    text = str(value).strip()
    return text or fallback


def _requirements_block(spec: Any) -> str:
    """Actual task requirements baked into check-step prompts."""
    goal = _spec_value_text(spec, TaskField.GOAL, "не указана")
    audience = _spec_value_text(spec, TaskField.AUDIENCE, "не указана")
    output_format = _spec_value_text(spec, TaskField.OUTPUT_FORMAT, "не указан")
    language = _spec_value_text(spec, TaskField.OUTPUT_LANGUAGE, "не указан")
    constraints = _spec_value_text(spec, TaskField.CONSTRAINTS, "не указаны")
    return (
        f"- Цель: {goal}\n"
        f"- Аудитория: {audience}\n"
        f"- Формат результата: {output_format}\n"
        f"- Язык результата: {language}\n"
        f"- Ограничения: {constraints}"
    )


def _chain_title(spec: Any) -> str:
    goal = _spec_value_text(spec, TaskField.GOAL, "")
    if goal:
        collapsed = " ".join(goal.split())
        return f"Цепочка: {collapsed[:80]}"
    request = " ".join((getattr(spec, "raw_request", "") or "").split())
    return f"Цепочка: {request[:80]}" if request else "Новая цепочка (шаблон)"


def _text_material_chain(spec: Any) -> list[ChainStep]:
    """Reference template: бриф → структура → черновик → проверка требований."""
    requirements = _requirements_block(spec)
    return [
        ChainStep(
            step_id="step_brief",
            title="Бриф по задаче",
            goal="Собрать требования задачи в краткий рабочий бриф",
            prompt_text=(
                "Составь краткий рабочий бриф для задачи по данным ниже. "
                "Включи разделы: цель материала; аудитория; ключевые сообщения; "
                "формат результата; ограничения; критерии приёмки. "
                "Ничего не выдумывай: используй только предоставленные данные "
                "задачи; если данных не хватает — пометь это явно как пробел."
            ),
            input_mode=INPUT_MODE_TASK_FIELDS,
            input_value=TaskField.GOAL.value,
            expected_format="Структурированный бриф списком",
        ),
        ChainStep(
            step_id="step_structure",
            title="Структура материала",
            goal="Составить структуру (план) материала по брифу",
            prompt_text=(
                "Составь структуру (план) материала по брифу ниже: разделы "
                "или блоки с кратким описанием содержания каждого и порядком. "
                "В начало включи краткую сводку требований из брифа (цель, "
                "аудитория, формат, ограничения), чтобы дальнейшие шаги "
                "видели их без обращения к брифу. Структура должна полностью "
                "закрывать цель и ограничения."
            ),
            input_mode=INPUT_MODE_FROM_STEP,
            from_step="step_brief",
            expected_format="План: сводка требований + упорядоченные блоки",
        ),
        ChainStep(
            step_id="step_draft",
            title="Черновик материала",
            goal="Написать полный черновик материала по структуре",
            prompt_text=(
                "Напиши полный черновик материала строго по структуре ниже "
                "(включая сводку требований в её начале). Соблюдай требования: "
                "цель, аудиторию, формат и ограничения. Пиши на русском языке. "
                "Не выдумывай факты; если данных не хватает — пометь пробел "
                "явно вместо выдумки."
            ),
            input_mode=INPUT_MODE_FROM_STEP,
            from_step="step_structure",
            expected_format="Готовый текст материала",
        ),
        ChainStep(
            step_id="step_check",
            title="Проверка требований",
            goal="Проверить черновик на соответствие требованиям задачи",
            prompt_text=(
                "Проверь материал ниже на соответствие требованиям задачи:\n"
                f"{requirements}\n\n"
                "Для каждого пункта верни вердикт «соответствует» или конкретное "
                "замечание (что именно не так и где). Если материал соответствует "
                "всем требованиям, верни «замечаний нет». Сам материал не "
                "переписывай и не дополняй: только проверка."
            ),
            input_mode=INPUT_MODE_FROM_STEP,
            from_step="step_draft",
            expected_format="Список замечаний или «замечаний нет»",
        ),
    ]


def _generic_chain(spec: Any) -> list[ChainStep]:
    """Generic template: подготовка → основной материал → проверка."""
    requirements = _requirements_block(spec)
    return [
        ChainStep(
            step_id="step_prepare",
            title="Подготовка",
            goal="Разобрать задачу: собрать ввод, требования и план работы",
            prompt_text=(
                "Разбери задачу по данным ниже: перечисли ввод (что дано), "
                "требования (что должно получиться) и план работы в 3-5 "
                "пунктах. Ничего не выдумывай; нехватку данных помечай явно."
            ),
            input_mode=INPUT_MODE_TASK_FIELDS,
            input_value=TaskField.GOAL.value,
            expected_format="Ввод, требования, план",
        ),
        ChainStep(
            step_id="step_main",
            title="Основной материал",
            goal="Выполнить основную работу задачи по плану",
            prompt_text=(
                "Выполни основную работу по задаче: подготовь основной "
                "материал (результат задачи), следуя вводу, требованиям и "
                "плану ниже. Соблюдай требования задачи и русский язык. "
                "Не выдумывай факты."
            ),
            input_mode=INPUT_MODE_FROM_STEP,
            from_step="step_prepare",
            expected_format="Основной материал задачи",
        ),
        ChainStep(
            step_id="step_check",
            title="Проверка результата",
            goal="Проверить результат на соответствие требованиям задачи",
            prompt_text=(
                "Проверь результат ниже на соответствие требованиям задачи:\n"
                f"{requirements}\n\n"
                "Для каждого пункта верни вердикт «соответствует» или "
                "конкретное замечание. Если всё соответствует, верни "
                "«замечаний нет». Результат не переписывай: только проверка."
            ),
            input_mode=INPUT_MODE_FROM_STEP,
            from_step="step_main",
            expected_format="Список замечаний или «замечаний нет»",
        ),
    ]


def template_decompose(spec: Any, classification: Any = None) -> Chain:
    """Build a chain from a FIXED Russian template (no network, no models).

    spec: prepared TaskSpec (requirement values are baked into prompts);
    classification: Optional[TaskClassification] — the primary/selected
    category picks the reference 4-step template for textual/marketing
    categories, the generic 3-step template otherwise.

    The result is ALWAYS origin="template": шаблонная декомпозиция,
    НЕ модельный анализ (честная пометка происхождения).
    """
    if spec is None or not hasattr(spec, "value"):
        raise ValueError(
            "Для декомпозиции нужна подготовленная задача (TaskSpec)."
        )
    selected = tuple(getattr(classification, "selected", ()) or ())
    primary = getattr(classification, "primary", None)
    categories = ({primary} if primary else set()) | set(selected)
    use_reference = bool(categories & TEXT_MATERIAL_CATEGORIES)
    steps = _text_material_chain(spec) if use_reference else _generic_chain(spec)
    return Chain(
        chain_id=new_chain_id(),
        task_id=None,
        title=_chain_title(spec),
        steps=steps,
        origin=ORIGIN_TEMPLATE,
    )
