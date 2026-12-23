"""Deterministic Russian templates for seed-prompt generation.

Every builder here is a PURE function of the task specification: no
randomness, no model calls, no hidden state. The same (spec, classification)
always renders byte-identical output.

Honesty rules encoded in the templates:

- Values from USER FACTS are embedded as-is.
- Values from analyzer ASSUMPTIONS are embedded with the explicit marker
  "(предположение анализатора)" — never silently presented as user data.
- Missing or declined data are NEVER invented: the section is omitted and
  the generator reports a Russian warning instead.
- Unsupported artifact kinds get an honest placeholder section, not a fake
  prompt.
"""

from __future__ import annotations

from typing import Optional

from ..task.classify import ARTIFACT_KINDS
from ..task.spec import TaskField, TaskSpec

#: Inline marker appended to assumption-based values in rendered templates.
ASSUMPTION_MARKER = "(предположение анализатора)"

#: Placeholder shown when a required value is absent and generation was
#: explicitly allowed for a not-ready task.
MISSING_PLACEHOLDER = "<не указано>"

#: Artifact kinds this generator can really render.
SUPPORTED_ARTIFACT_KINDS = (
    "text_prompt", "system_prompt", "skill_md", "prompt_chain", "code",
)


def _single(spec: TaskSpec, field: TaskField) -> Optional[str]:
    """Single-value read: str value or None (multi-value fields joined)."""
    value = spec.value(field)
    if value is None:
        return None
    if isinstance(value, tuple):
        return " ".join(value)
    return value


def _multi(spec: TaskSpec, field: TaskField) -> tuple[str, ...]:
    """Multi-value read: tuple of strings (never None)."""
    value = spec.value(field)
    if value is None:
        return ()
    if isinstance(value, str):
        return (value,)
    return tuple(value)


def mark_value(value: str, is_assumption: bool) -> str:
    """Append the assumption marker to analyzer-inferred values."""
    if not is_assumption:
        return value
    return f"{value} {ASSUMPTION_MARKER}"


def is_assumption(spec: TaskSpec, field: TaskField) -> bool:
    return spec.has_value(field) and not spec.is_user_confirmed(field)


# ---------------------------------------------------------------------------
# Template bodies (one function per supported artifact kind)
# ---------------------------------------------------------------------------


def render_text_prompt(spec: TaskSpec) -> str:
    """Universal text prompt: goal, data, constraints, format, rules."""
    goal = _single(spec, TaskField.GOAL)
    audience = _single(spec, TaskField.AUDIENCE)
    source = _multi(spec, TaskField.SOURCE_DATA)
    constraints = _multi(spec, TaskField.CONSTRAINTS)
    fmt = _single(spec, TaskField.OUTPUT_FORMAT)
    lang = _single(spec, TaskField.OUTPUT_LANGUAGE)
    model = _single(spec, TaskField.TARGET_MODEL)

    lines: list[str] = ["# Задача", mark_value(goal, is_assumption(spec, TaskField.GOAL)) if goal else MISSING_PLACEHOLDER]
    if audience:
        lines += ["", "# Аудитория", mark_value(audience, is_assumption(spec, TaskField.AUDIENCE))]
    if source:
        lines += ["", "# Исходные данные"]
        lines += [f"- {mark_value(item, is_assumption(spec, TaskField.SOURCE_DATA))}" for item in source]
    if constraints:
        lines += ["", "# Ограничения"]
        lines += [f"- {mark_value(item, is_assumption(spec, TaskField.CONSTRAINTS))}" for item in constraints]
    if fmt:
        lines += ["", "# Формат результата", mark_value(fmt, is_assumption(spec, TaskField.OUTPUT_FORMAT))]
    if lang:
        lines += ["", "# Язык результата", mark_value(lang, is_assumption(spec, TaskField.OUTPUT_LANGUAGE))]
    if model:
        lines += ["", "# Целевая модель",
                  f"Промпт предназначен для модели: {mark_value(model, is_assumption(spec, TaskField.TARGET_MODEL))}."]
    lines += ["", "# Требования к ответу"]
    lines += [
        "1. Точно следуй задаче, не отступай от цели.",
        "2. Соблюдай все перечисленные ограничения.",
        "3. Не выдумывай факты, которых нет в исходных данных; "
        "если данных не хватает — прямо скажи об этом.",
    ]
    if fmt:
        lines.append("4. Верни результат в указанном формате.")
    else:
        lines.append("4. Верни результат структурированным текстом; формат при необходимости уточни.")
    return "\n".join(lines)


def render_system_prompt(spec: TaskSpec) -> str:
    """System prompt for an agent: role, task, rules, output contract."""
    goal = _single(spec, TaskField.GOAL)
    audience = _single(spec, TaskField.AUDIENCE)
    constraints = _multi(spec, TaskField.CONSTRAINTS)
    fmt = _single(spec, TaskField.OUTPUT_FORMAT)
    lang = _single(spec, TaskField.OUTPUT_LANGUAGE)

    lines: list[str] = [
        "# Роль",
        "Ты — ИИ-агент, помогающий пользователю с его запросами.",
        "",
        "# Задача",
        mark_value(goal, is_assumption(spec, TaskField.GOAL)) if goal else MISSING_PLACEHOLDER,
        "",
        "# Правила",
        "1. Выполняй задачу строго по цели; не выходи за её пределы.",
        "2. Не выдумывай факты и данные, которых нет во входе.",
        "3. Если входных данных недостаточно — задай уточняющий вопрос "
        "или прямо сообщи о нехватке данных.",
    ]
    if constraints:
        lines += ["", "# Ограничения"]
        lines += [f"- {mark_value(item, is_assumption(spec, TaskField.CONSTRAINTS))}" for item in constraints]
    if audience:
        lines += ["", "# Аудитория", mark_value(audience, is_assumption(spec, TaskField.AUDIENCE))]
    if fmt:
        lines += ["", "# Формат ответа", mark_value(fmt, is_assumption(spec, TaskField.OUTPUT_FORMAT))]
    else:
        lines += ["", "# Формат ответа", "Отвечай структурированным текстом."]
    if lang:
        lines += ["", "# Язык ответа", mark_value(lang, is_assumption(spec, TaskField.OUTPUT_LANGUAGE))]
    return "\n".join(lines)


def render_skill_md(spec: TaskSpec) -> str:
    """SKILL.md skill file skeleton for the task's goal."""
    goal = _single(spec, TaskField.GOAL)
    source = _multi(spec, TaskField.SOURCE_DATA)
    constraints = _multi(spec, TaskField.CONSTRAINTS)
    fmt = _single(spec, TaskField.OUTPUT_FORMAT)

    goal_text = mark_value(goal, is_assumption(spec, TaskField.GOAL)) if goal else MISSING_PLACEHOLDER
    description = (goal or "Навык, созданный студией промптов")[:200]
    lines: list[str] = [
        "---",
        "name: studio-generated-skill",
        f"description: {description}",
        "---",
        "",
        f"# Skill: {goal_text}",
        "",
        "## Когда использовать",
        f"Используй этот навык, когда запрос пользователя относится к задаче: {goal_text}.",
        "",
        "## Инструкции",
        "1. Прочитай запрос пользователя и соотнеси его с задачей навыка.",
        "2. Выполни задачу по шагам, без пропусков.",
        "3. Проверь результат на соответствие цели перед выдачей.",
    ]
    if source:
        lines += ["", "## Исходные данные"]
        lines += [f"- {mark_value(item, is_assumption(spec, TaskField.SOURCE_DATA))}" for item in source]
    if constraints:
        lines += ["", "## Ограничения"]
        lines += [f"- {mark_value(item, is_assumption(spec, TaskField.CONSTRAINTS))}" for item in constraints]
    if fmt:
        lines += ["", "## Формат результата", mark_value(fmt, is_assumption(spec, TaskField.OUTPUT_FORMAT))]
    return "\n".join(lines)


def render_prompt_chain(spec: TaskSpec) -> str:
    """Prompt chain: 2-4 deterministic steps built from goal/constraints.

    Steps: (1) data preparation, (2) main execution, (3) result check,
    (4) finalization — the last one only when a format or language is set.
    """
    goal = _single(spec, TaskField.GOAL)
    source = _multi(spec, TaskField.SOURCE_DATA)
    constraints = _multi(spec, TaskField.CONSTRAINTS)
    fmt = _single(spec, TaskField.OUTPUT_FORMAT)
    lang = _single(spec, TaskField.OUTPUT_LANGUAGE)

    goal_text = mark_value(goal, is_assumption(spec, TaskField.GOAL)) if goal else MISSING_PLACEHOLDER
    cons_text = "; ".join(constraints) if constraints else ""
    steps: list[tuple[str, str]] = []

    prepare = (
        f"Подготовь исходные данные для задачи: «{goal_text}». "
        + (
            f"Исходные данные: {'; '.join(source)}. "
            if source
            else "Исходные данные не предоставлены — работай с тем, что есть, ничего не выдумывая. "
        )
        + "Верни краткое резюме подготовленных данных."
    )
    steps.append(("Шаг 1. Подготовка данных", prepare))

    execute = (
        f"Выполни основную задачу: «{goal_text}». "
        "Используй подготовленные данные из предыдущего шага. "
        + (f"Соблюдай ограничения: {cons_text}. " if cons_text else "")
        + (f"Верни результат в формате: {fmt}." if fmt else "Верни результат структурированным текстом.")
    )
    steps.append(("Шаг 2. Основное выполнение", execute))

    check = (
        f"Проверь результат шага 2 на соответствие цели «{goal_text}»"
        + (f" и ограничениям ({cons_text})" if cons_text else "")
        + ". Перечисли найденные несоответствия и исправь их."
    )
    steps.append(("Шаг 3. Проверка результата", check))

    if fmt or lang:
        finalize = "Приведи итоговый результат к требуемому виду"
        if fmt:
            finalize += f": формат — {mark_value(fmt, is_assumption(spec, TaskField.OUTPUT_FORMAT))}"
            if lang:
                finalize += ";"
        if lang:
            finalize += f" язык — {mark_value(lang, is_assumption(spec, TaskField.OUTPUT_LANGUAGE))}"
        finalize += "."
        steps.append(("Шаг 4. Финализация", finalize))

    lines: list[str] = [f"# Цепочка промптов: {goal_text}", ""]
    for title, body in steps:
        lines += [f"## {title}", body, ""]
    return "\n".join(lines).strip()


def render_code(spec: TaskSpec) -> str:
    """Code-generation prompt: task, input, code requirements, format."""
    goal = _single(spec, TaskField.GOAL)
    source = _multi(spec, TaskField.SOURCE_DATA)
    constraints = _multi(spec, TaskField.CONSTRAINTS)
    fmt = _single(spec, TaskField.OUTPUT_FORMAT)
    lang = _single(spec, TaskField.OUTPUT_LANGUAGE)

    lines: list[str] = [
        "# Задача",
        mark_value(goal, is_assumption(spec, TaskField.GOAL)) if goal else MISSING_PLACEHOLDER,
        "",
        "# Входные данные",
    ]
    if source:
        lines += [f"- {mark_value(item, is_assumption(spec, TaskField.SOURCE_DATA))}" for item in source]
    else:
        lines.append("Входные данные не предоставлены — опиши ожидаемый формат входа.")
    lines += [
        "",
        "# Требования к коду",
        "1. Код должен полностью решать задачу.",
        "2. Добавь комментарии к неочевидным участкам кода.",
        "3. Предусмотри обработку ошибок и крайних случаев.",
        "4. Если язык программирования не указан явно, используй Python.",
    ]
    if constraints:
        lines += ["", "# Ограничения"]
        lines += [f"- {mark_value(item, is_assumption(spec, TaskField.CONSTRAINTS))}" for item in constraints]
    lines += [
        "",
        "# Формат результата",
        mark_value(fmt, is_assumption(spec, TaskField.OUTPUT_FORMAT))
        if fmt
        else "Полный код в одном блоке и краткое пояснение по использованию.",
    ]
    if lang:
        lines += ["", "# Язык результата", mark_value(lang, is_assumption(spec, TaskField.OUTPUT_LANGUAGE))]
    return "\n".join(lines)


def render_unsupported(kind: str) -> str:
    """Honest placeholder for artifact kinds the generator cannot render."""
    info = ARTIFACT_KINDS.get(kind)
    title = info.title_ru if info is not None else kind
    return (
        "[Заглушка с честным объяснением] Генератор исходных (seed) промптов "
        f"пока не поддерживает артефакт «{title}». Этот раздел — объяснение, "
        "а не сгенерированный промпт."
    )


#: Renderers for supported artifact kinds.
RENDERERS = {
    "text_prompt": render_text_prompt,
    "system_prompt": render_system_prompt,
    "skill_md": render_skill_md,
    "prompt_chain": render_prompt_chain,
    "code": render_code,
}


def render_artifact(spec: TaskSpec, kind: str) -> tuple[str, bool]:
    """Render one artifact kind. Returns (text, supported)."""
    renderer = RENDERERS.get(kind)
    if renderer is None:
        return render_unsupported(kind), False
    return renderer(spec), True


def artifact_title_ru(kind: str) -> str:
    """Russian display title of an artifact kind (fallback: the id)."""
    info = ARTIFACT_KINDS.get(kind)
    return info.title_ru if info is not None else kind
