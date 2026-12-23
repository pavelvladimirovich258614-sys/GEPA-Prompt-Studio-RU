"""Chain data model (workstream B, contract .dev_contracts3.md §B).

A chain is an ORDERED list of steps executed sequentially by ChainExecutor
(executor.py). This module holds only the data model and its (de)serialization:

- ChainStep: one prompt step — stable unique step_id, title, goal,
  prompt_text (or prompt_version_id for the future version binding),
  input_mode (literal | task_fields | from_step), expected_format
  (free text for a human), model_selector (None = the default TASK role)
  and the run-state fields (state, result_text, error, calls, cost_note).
- Chain: chain_id, optional task_id, title, ordered steps, origin
  (template | manual), schema_version, created_at/updated_at.

Honesty rules:

- Model objects ACCEPT empty user-meaningful fields (title/prompt/step_id):
  emptiness is reported as a validation PROBLEM (validation.py), never
  silently "fixed" here; from_dict rejects only wrong SHAPES (types,
  unknown enum values) with Russian messages.
- Run-state fields (state/result/error/calls) are plain data; nothing in
  this module executes prompts or interprets results as instructions.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Optional

__all__ = [
    "SCHEMA_VERSION",
    "INPUT_MODES",
    "INPUT_MODE_LITERAL",
    "INPUT_MODE_TASK_FIELDS",
    "INPUT_MODE_FROM_STEP",
    "ORIGINS",
    "ORIGIN_TEMPLATE",
    "ORIGIN_MANUAL",
    "STEP_STATES",
    "STATE_PENDING",
    "STATE_RUNNING",
    "STATE_DONE",
    "STATE_FAILED",
    "STATE_STOPPED",
    "STATE_SKIPPED",
    "ChainModelError",
    "ModelSelector",
    "ChainStep",
    "Chain",
    "new_chain_id",
    "new_step_id",
    "utcnow_iso",
]

#: Current serialization version of chains/chain steps.
SCHEMA_VERSION = 1

# -- input modes -------------------------------------------------------------
INPUT_MODE_LITERAL = "literal"            # input_value: literal text
INPUT_MODE_TASK_FIELDS = "task_fields"    # input_value: TaskField name
INPUT_MODE_FROM_STEP = "from_step"        # from_step: previous step's id
INPUT_MODES = (
    INPUT_MODE_LITERAL, INPUT_MODE_TASK_FIELDS, INPUT_MODE_FROM_STEP,
)

# -- origins -----------------------------------------------------------------
ORIGIN_TEMPLATE = "template"  # built by template_decompose (NOT model analysis)
ORIGIN_MANUAL = "manual"      # built by hand (user/API)
ORIGINS = (ORIGIN_TEMPLATE, ORIGIN_MANUAL)

# -- step states (user-visible strings in the app) ---------------------------
STATE_PENDING = "pending"    # not started
STATE_RUNNING = "running"    # provider call in flight
STATE_DONE = "done"          # executed, non-empty result kept
STATE_FAILED = "failed"      # provider error / empty result
STATE_STOPPED = "stopped"    # interrupted by user stop or budget before its call
STATE_SKIPPED = "skipped"    # never started: an earlier step stopped/failed
STEP_STATES = (
    STATE_PENDING, STATE_RUNNING, STATE_DONE,
    STATE_FAILED, STATE_STOPPED, STATE_SKIPPED,
)


class ChainModelError(ValueError):
    """Invalid chain/step data SHAPE (Russian user-facing message).

    Empty values are NOT model errors: they are validation problems
    (see validation.py). Only wrong types and unknown enum values land here.
    """


def utcnow_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def new_chain_id() -> str:
    return uuid.uuid4().hex[:12]


def new_step_id() -> str:
    return "step-" + uuid.uuid4().hex[:8]


def _ru_type_error(field_ru: str, value: Any, expected: str) -> ChainModelError:
    return ChainModelError(
        f"Поле «{field_ru}» должно быть {expected}, "
        f"получен тип {type(value).__name__}."
    )


def _optional_str(value: Any, field_ru: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise _ru_type_error(field_ru, value, "строкой")
    return value


@dataclass
class ModelSelector:
    """Explicit model choice for one step (connection + model).

    None on ChainStep.model_selector means: use the default TASK-role
    provider resolved by the executor's task_provider_resolver.
    """

    connection_id: str
    model_id: str

    def to_dict(self) -> dict:
        return {
            "connection_id": self.connection_id,
            "model_id": self.model_id,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ModelSelector":
        if not isinstance(data, dict):
            raise _ru_type_error("model_selector", data, "объектом {connection_id, model_id}")
        connection_id = data.get("connection_id")
        model_id = data.get("model_id")
        if not isinstance(connection_id, str) or not connection_id.strip():
            raise ChainModelError(
                "model_selector должен содержать непустой connection_id."
            )
        if not isinstance(model_id, str) or not model_id.strip():
            raise ChainModelError(
                "model_selector должен содержать непустой model_id."
            )
        return cls(connection_id=connection_id.strip(), model_id=model_id.strip())


@dataclass
class ChainStep:
    """One sequential step: a prompt executed once through one provider.

    input_mode semantics:
    - literal:     input_value holds the literal input text;
    - task_fields: input_value holds a TaskField name; its value comes from
                   the task spec at execution time;
    - from_step:   from_step holds the PREVIOUS step's id; its result is
                   substituted AS DATA (never executed as instructions).

    Run-state fields (state/result_text/error/calls/cost_note) are managed
    by ChainExecutor; freshly built steps start as STATE_PENDING.
    """

    step_id: str
    title: str
    goal: str = ""
    prompt_text: str = ""
    prompt_version_id: Optional[str] = None
    input_mode: str = INPUT_MODE_LITERAL
    input_value: Optional[str] = None
    from_step: Optional[str] = None
    expected_format: str = ""
    model_selector: Optional[ModelSelector] = None
    state: str = STATE_PENDING
    result_text: Optional[str] = None
    error: Optional[str] = None
    calls: int = 0
    cost_note: str = ""

    def __post_init__(self) -> None:
        if not isinstance(self.step_id, str):
            raise _ru_type_error("step_id", self.step_id, "строкой")
        if not isinstance(self.title, str):
            raise _ru_type_error("title", self.title, "строкой")
        if not isinstance(self.goal, str):
            raise _ru_type_error("goal", self.goal, "строкой")
        if not isinstance(self.prompt_text, str):
            raise _ru_type_error("prompt_text", self.prompt_text, "строкой")
        if self.input_mode not in INPUT_MODES:
            raise ChainModelError(
                f"Недопустимый режим входа «{self.input_mode}». "
                f"Доступны: {', '.join(INPUT_MODES)}."
            )
        if self.state not in STEP_STATES:
            raise ChainModelError(
                f"Недопустимое состояние шага «{self.state}». "
                f"Доступны: {', '.join(STEP_STATES)}."
            )
        self.input_value = _optional_str(self.input_value, "input_value")
        self.from_step = _optional_str(self.from_step, "from_step")
        self.expected_format = str(self.expected_format or "")
        self.cost_note = str(self.cost_note or "")
        if not isinstance(self.calls, int) or isinstance(self.calls, bool):
            raise _ru_type_error("calls", self.calls, "целым числом")
        if self.calls < 0:
            raise ChainModelError("Число вызовов шага не может быть отрицательным.")
        if self.result_text is not None and not isinstance(self.result_text, str):
            self.result_text = str(self.result_text)
        if self.error is not None and not isinstance(self.error, str):
            self.error = str(self.error)

    # -- serialization -------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "step_id": self.step_id,
            "title": self.title,
            "goal": self.goal,
            "prompt_text": self.prompt_text,
            "prompt_version_id": self.prompt_version_id,
            "input_mode": self.input_mode,
            "input_value": self.input_value,
            "from_step": self.from_step,
            "expected_format": self.expected_format,
            "model_selector": (
                self.model_selector.to_dict() if self.model_selector else None
            ),
            "state": self.state,
            "result_text": self.result_text,
            "error": self.error,
            "calls": self.calls,
            "cost_note": self.cost_note,
        }

    @classmethod
    def from_dict(cls, data: Any) -> "ChainStep":
        if not isinstance(data, dict):
            raise _ru_type_error("Шаг цепочки", data, "объектом (dict)")
        selector = data.get("model_selector")
        return cls(
            step_id=data.get("step_id") or "",
            title=data.get("title") or "",
            goal=data.get("goal") or "",
            prompt_text=data.get("prompt_text") or "",
            prompt_version_id=_optional_str(
                data.get("prompt_version_id"), "prompt_version_id"
            ),
            input_mode=data.get("input_mode") or INPUT_MODE_LITERAL,
            input_value=_optional_str(data.get("input_value"), "input_value"),
            from_step=_optional_str(data.get("from_step"), "from_step"),
            expected_format=data.get("expected_format") or "",
            model_selector=(
                ModelSelector.from_dict(selector) if selector is not None else None
            ),
            state=data.get("state") or STATE_PENDING,
            result_text=_optional_str(data.get("result_text"), "result_text"),
            error=_optional_str(data.get("error"), "error"),
            calls=data.get("calls") or 0,
            cost_note=data.get("cost_note") or "",
        )

    def reset_run_state(self) -> None:
        """Clear run-state fields (a fresh execution of this step)."""
        self.state = STATE_PENDING
        self.result_text = None
        self.error = None
        self.calls = 0
        self.cost_note = ""


@dataclass
class Chain:
    """An ordered chain of steps (sequential execution model)."""

    chain_id: str
    title: str
    steps: list[ChainStep] = field(default_factory=list)
    task_id: Optional[str] = None
    origin: str = ORIGIN_MANUAL
    schema_version: int = SCHEMA_VERSION
    created_at: str = field(default_factory=utcnow_iso)
    updated_at: str = field(default_factory=utcnow_iso)

    def __post_init__(self) -> None:
        if not isinstance(self.chain_id, str) or not isinstance(self.title, str):
            raise ChainModelError("chain_id и title должны быть строками.")
        if self.origin not in ORIGINS:
            raise ChainModelError(
                f"Недопустимое происхождение цепочки «{self.origin}». "
                f"Доступны: {', '.join(ORIGINS)}."
            )
        if not isinstance(self.steps, list):
            raise ChainModelError("steps должен быть списком шагов.")
        if any(not isinstance(step, ChainStep) for step in self.steps):
            raise ChainModelError(
                "steps должен содержать только шаги ChainStep."
            )
        self.task_id = _optional_str(self.task_id, "task_id")
        if not isinstance(self.schema_version, int) or isinstance(self.schema_version, bool):
            raise _ru_type_error("schema_version", self.schema_version, "целым числом")

    # -- helpers -------------------------------------------------------------

    def touch(self) -> None:
        self.updated_at = utcnow_iso()

    def step_by_id(self, step_id: Optional[str]) -> Optional[ChainStep]:
        if not step_id:
            return None
        for step in self.steps:
            if step.step_id == step_id:
                return step
        return None

    # -- serialization -------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "schema_version": self.schema_version,
            "chain_id": self.chain_id,
            "task_id": self.task_id,
            "title": self.title,
            "origin": self.origin,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
            "steps": [step.to_dict() for step in self.steps],
        }

    @classmethod
    def from_dict(cls, data: Any) -> "Chain":
        if not isinstance(data, dict):
            raise _ru_type_error("Цепочка", data, "объектом (dict)")
        steps_raw = data.get("steps")
        if steps_raw is None:
            steps_raw = []
        if not isinstance(steps_raw, list):
            raise ChainModelError("steps должен быть списком шагов.")
        # Extra row keys from the store (e.g. "status" of the last run) are
        # intentionally ignored here: they are row metadata, not chain data.
        return cls(
            chain_id=data.get("chain_id") or "",
            title=data.get("title") or "",
            steps=[ChainStep.from_dict(item) for item in steps_raw],
            task_id=data.get("task_id"),
            origin=data.get("origin") or ORIGIN_MANUAL,
            schema_version=data.get("schema_version") or SCHEMA_VERSION,
            created_at=data.get("created_at") or utcnow_iso(),
            updated_at=data.get("updated_at") or utcnow_iso(),
        )
