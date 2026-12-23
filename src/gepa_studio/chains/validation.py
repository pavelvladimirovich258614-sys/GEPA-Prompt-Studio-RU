"""Chain validation (workstream B, contract .dev_contracts3.md §B).

validate_chain(chain, task_spec=None, store=None, *, for_run=False) returns
a list of PROBLEMS in RUSSIAN (user-facing in the app; [] when the chain is
valid). It never mutates the chain and never performs provider calls.

Checks:

- empty chain title / no steps;
- per step: empty step_id / title / prompt_text, unknown input_mode;
- duplicate step_id (must be unique within the chain);
- from_step referencing a NON-EXISTENT step;
- SELF reference and FORWARD reference: in the sequential model a step may
  only reference the PREVIOUS steps; a self/forward link is a problem;
- an EXPLICIT cycle check over the from_step links (walk the reference
  graph) even though the sequential rule above already makes cycles
  impossible via forward links — defense in depth, as the contract requires;
- empty REQUIRED input: an empty literal input_value; task_fields naming an
  unknown TaskField or (when task_spec is given) a field without a value;
  from_step mode without a from_step id;
- model_selector (only when `store` is passed): unknown/disabled
  connection, unknown/disabled model — the store is duck-typed as an object
  exposing ``connections`` (id -> config with .enabled) and
  ``model_registry`` ((connection_id, model_id) -> entry with .enabled),
  exactly like the app's AppContext;
- for_run=True adds run-time checks: a from_step reference to an earlier
  step that currently has NO result and will not produce one (it already
  failed / was stopped / skipped, or is marked done with an empty result).

Empty fields are PROBLEMS (reported, not raised): the model layer accepts
them so the API can answer 400 with the full problem list.
"""

from __future__ import annotations

from typing import Any, Optional

from .model import (
    INPUT_MODES,
    INPUT_MODE_FROM_STEP,
    INPUT_MODE_LITERAL,
    INPUT_MODE_TASK_FIELDS,
    STATE_DONE,
    STATE_FAILED,
    STATE_SKIPPED,
    STATE_STOPPED,
    Chain,
    ChainStep,
)

__all__ = ["validate_chain", "ChainValidationError"]

_TASK_FIELD_NAMES_RU = (
    "goal, audience, source_data, constraints, output_format, "
    "output_language, target_model, evaluation_criteria"
)


class ChainValidationError(ValueError):
    """The chain has validation problems; a run was NOT started.

    .problems holds the full Russian problem list (the same strings
    validate_chain returned); the API maps this to 400 with the list.
    """

    def __init__(self, problems: list[str]):
        self.problems = list(problems)
        super().__init__(
            "Цепочка не прошла проверку: "
            + " ".join(self.problems)
        )


def _step_label(index: int, step: ChainStep) -> str:
    """Human-readable step reference for problem messages (1-based)."""
    title = (step.title or "").strip()
    if title:
        return f"Шаг {index} «{title}»"
    return f"Шаг {index}"


def _spec_value_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, tuple):
        return "\n".join(str(item) for item in value)
    return str(value)


def _validate_model_selector(
    problems: list[str], index: int, step: ChainStep, store: Any
) -> None:
    """Check the step's model_selector against the app-like store."""
    selector = step.model_selector
    if selector is None:
        return
    prefix = _step_label(index, step)
    if not selector.connection_id or not selector.model_id:
        problems.append(
            f"{prefix}: model_selector должен содержать connection_id и model_id."
        )
        return
    connections = getattr(store, "connections", None)
    registry = getattr(store, "model_registry", None)
    if connections is None or registry is None:
        # A store without the expected attributes: skip silently (nothing
        # to check against) — provider resolution will fail loudly at run.
        return
    connection = None
    try:
        connection = connections.get(selector.connection_id)
    except (KeyError, ValueError, TypeError):
        connection = None
    if connection is None:
        problems.append(
            f"{prefix}: подключение «{selector.connection_id}» не найдено."
        )
        return
    if not bool(getattr(connection, "enabled", True)):
        problems.append(
            f"{prefix}: подключение «{selector.connection_id}» отключено; "
            "включите его или выберите другое."
        )
        return
    entry = None
    try:
        entry = registry.get(selector.connection_id, selector.model_id)
    except (KeyError, ValueError, TypeError):
        entry = None
    if entry is None:
        problems.append(
            f"{prefix}: модель «{selector.model_id}» не найдена в каталоге "
            f"подключения «{selector.connection_id}»."
        )
        return
    if not bool(getattr(entry, "enabled", True)):
        problems.append(
            f"{prefix}: модель «{selector.model_id}» отключена; "
            "включите её или выберите другую."
        )


def _detect_cycles(problems: list[str], id_by_step: dict[int, str], steps: list[ChainStep]) -> None:
    """Explicit from_step-graph cycle detection (defense in depth).

    The sequential rule (previous steps only) already excludes cycles via
    forward links, but the contract requires an explicit check: walk each
    step's from_step links and report one cycle per connected loop.
    """
    edges: dict[str, Optional[str]] = {}
    for step in steps:
        if step.from_step and step.from_step in id_by_step.values():
            edges[step.step_id] = step.from_step
        else:
            edges[step.step_id] = None
    visited: set[str] = set()
    reported: set[frozenset[str]] = set()
    for start in edges:
        if start in visited:
            continue
        path: list[str] = []
        position: dict[str, int] = {}
        current: Optional[str] = start
        while current is not None and current in edges and current not in visited:
            if current in position:
                loop = frozenset(path[position[current]:])
                if loop not in reported:
                    reported.add(loop)
                    cycle_path = " → ".join(path[position[current]:] + [current])
                    problems.append(
                        f"Обнаружен цикл ссылок from_step: {cycle_path}. "
                        "Циклы в цепочке недопустимы: исполнение никогда бы "
                        "не завершилось."
                    )
                break
            position[current] = len(path)
            path.append(current)
            current = edges[current]
        visited.update(path)


def validate_chain(
    chain: Chain,
    task_spec: Any = None,
    store: Any = None,
    *,
    for_run: bool = False,
) -> list[str]:
    """Validate a chain; return a list of Russian problems ([] = valid).

    task_spec: the prepared TaskSpec (checks task_fields values exist);
    store: an AppContext-like object (checks model_selector connections and
    models); for_run=True adds run-time checks (results of referenced steps).
    """
    problems: list[str] = []
    if not (chain.title or "").strip():
        problems.append("Не указано название цепочки.")
    if not chain.steps:
        problems.append("Цепочка не содержит шагов: добавьте хотя бы один шаг.")
        return problems

    id_by_step: dict[int, str] = {}
    seen_ids: dict[str, int] = {}
    for index, step in enumerate(chain.steps, start=1):
        prefix = _step_label(index, step)
        if not (step.step_id or "").strip():
            problems.append(
                f"{prefix}: не указан идентификатор шага (step_id)."
            )
        elif step.step_id in seen_ids:
            problems.append(
                f"{prefix}: идентификатор шага «{step.step_id}» повторяет "
                f"идентификатор шага {seen_ids[step.step_id]}: идентификаторы "
                "должны быть уникальны в пределах цепочки."
            )
        else:
            seen_ids[step.step_id] = index
        id_by_step[index] = step.step_id

        if not (step.title or "").strip():
            problems.append(f"{prefix}: не указано название шага.")
        if not (step.prompt_text or "").strip():
            problems.append(f"{prefix}: не указан текст промпта шага.")
        if step.input_mode not in INPUT_MODES:
            problems.append(
                f"{prefix}: неизвестный режим входа «{step.input_mode}» "
                f"(доступны: {', '.join(INPUT_MODES)})."
            )

        # -- required input emptiness ------------------------------------
        if step.input_mode == INPUT_MODE_LITERAL:
            if step.input_value is None or not step.input_value.strip():
                problems.append(
                    f"{prefix}: не заполнены входные данные шага "
                    "(режим «literal»: входной текст пуст)."
                )
        elif step.input_mode == INPUT_MODE_TASK_FIELDS:
            field_name = (step.input_value or "").strip()
            if not field_name:
                problems.append(
                    f"{prefix}: не указано поле задачи (input_value) "
                    "для режима «task_fields»."
                )
            elif not _is_known_task_field(field_name):
                problems.append(
                    f"{prefix}: «{field_name}» — неизвестное поле задачи; "
                    f"доступные поля: {_TASK_FIELD_NAMES_RU}."
                )
            elif task_spec is not None:
                value = _spec_field_value(task_spec, field_name)
                if value is None:
                    problems.append(
                        f"{prefix}: поле задачи «{field_name}» не заполнено "
                        "(в подготовленной задаче нет значения); заполните "
                        "его в задаче или выберите другой вход."
                    )
        elif step.input_mode == INPUT_MODE_FROM_STEP and not (step.from_step or "").strip():
            problems.append(
                f"{prefix}: режим «from_step» требует идентификатор "
                "предыдущего шага (from_step)."
            )

        if store is not None:
            _validate_model_selector(problems, index, step, store)

    # -- from_step references --------------------------------------------
    for index, step in enumerate(chain.steps, start=1):
        ref = (step.from_step or "").strip()
        if not ref:
            continue
        prefix = _step_label(index, step)
        if not (step.step_id or "").strip():
            continue  # step_id problems already reported
        if ref == step.step_id:
            problems.append(
                f"{prefix}: шаг ссылается сам на себя (from_step) — "
                "циклы недопустимы."
            )
            continue
        if ref not in seen_ids:
            problems.append(
                f"{prefix}: from_step ссылается на несуществующий шаг «{ref}»."
            )
            continue
        ref_index = seen_ids[ref]
        if ref_index > index:
            problems.append(
                f"{prefix}: from_step указывает на шаг {ref_index} «{ref}», "
                "который идёт позже: в последовательной цепочке допустимы "
                "ссылки только на предыдущие шаги."
            )
        elif for_run:
            referenced = chain.steps[ref_index - 1]
            if referenced.state in (STATE_FAILED, STATE_STOPPED, STATE_SKIPPED) or (
                referenced.state == STATE_DONE
                and not (referenced.result_text or "").strip()
            ):
                problems.append(
                    f"{prefix}: предыдущий шаг «{ref}» не имеет результата "
                    "для подстановки (он не выполнен или завершился без "
                    "результата); выполните его или удалите ссылку."
                )

    _detect_cycles(problems, id_by_step, chain.steps)
    return problems


def _is_known_task_field(field_name: str) -> bool:
    from ..task.spec import TaskField

    try:
        TaskField(field_name)
    except ValueError:
        return False
    return True


def _spec_field_value(task_spec: Any, field_name: str) -> Any:
    from ..task.spec import TaskField

    try:
        return task_spec.value(TaskField(field_name))
    except (ValueError, AttributeError, KeyError):
        return None
