"""Workstream B tests: chain decomposition, validation, executor, API.

Covers (.dev_contracts3.md §B):

- Chain / ChainStep data model: round-trips and strict deserialization
  (Russian error messages);
- template_decompose: the reference 4-step template (бриф → структура
  материала → черновик → проверка требований) for textual/marketing
  categories, the generic 3-step template otherwise; origin=template
  everywhere; it is a TEMPLATE decomposition, never model analysis;
- validate_chain: empty fields, duplicate step ids, unknown / self /
  forward from_step references, explicit cycles, empty required inputs,
  model_selector against an unknown/disabled connection or model,
  for_run checks for resultless previous steps — all with RUSSIAN problems;
- ChainExecutor on MockProvider (no network): full run of the mandatory
  бриф → структура → черновик → проверка требований scenario; stop before
  the run / between steps / during a step (sent answers are kept, later
  calls never happen); a failing step (fail_with) → error, earlier steps
  kept, later steps never called, NO automatic retry; previous-step
  substitution as DATA (framing + do-not-execute instruction); budget
  errors → stopped_by_budget;
- ChainStore protocol against an in-memory fake + ONE integration test
  against the real HistoryStore (the chains table is added by workstream
  A in parallel; until then that single test fails BY DESIGN — see the
  report; every other check runs on the fake);
- chains API (register(app), X-Studio-Request required for mutations):
  POST/GET/PUT/DELETE /api/chains..., validate endpoint, honest 501 stub
  for POST /api/chains/{id}/runs (the shared RunManager wiring belongs to
  the coordinator; these tests call ChainExecutor directly instead).

Honesty: nothing here claims GEPA-optimization or model analysis for
chain execution/decomposition; demo providers are mocks, not cloud models.
"""

from __future__ import annotations

import threading
from typing import Any, Callable, Optional

import pytest
from fastapi.testclient import TestClient

from gepa_studio.app import create_app
from gepa_studio.chains import (
    INPUT_MODE_FROM_STEP,
    INPUT_MODE_LITERAL,
    INPUT_MODE_TASK_FIELDS,
    ORIGIN_MANUAL,
    ORIGIN_TEMPLATE,
    STATE_DONE,
    STATE_FAILED,
    STATE_PENDING,
    STATE_RUNNING,
    STATE_SKIPPED,
    STATE_STOPPED,
    Chain,
    ChainRunStatus,
    ChainStep,
    ChainValidationError,
    InMemoryChainStore,
    ModelSelector,
    template_decompose,
    validate_chain,
)
from gepa_studio.chains.executor import (
    ChainExecutor,
    build_step_message,
)
from gepa_studio.chains.model import ChainModelError
from gepa_studio.pricing import CostTracker
from gepa_studio.providers.mock import MockProvider
from gepa_studio.secrets import FileSecretStore
from gepa_studio.task import TaskClassification, TaskField, TaskSpec
from gepa_studio.types import BudgetExceededError

PORT = 8765

MARKETING_REQUEST = (
    "Напиши продающий пост для Telegram-канала о новом курсе по "
    "промпт-инжиниринге. Цель: записать людей на бесплатный вебинар. "
    "Аудитория: владельцы малого бизнеса. Формат: пост до 800 символов. "
    "Язык: русский. Ограничения: без обещаний дохода."
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def make_spec(**overrides: str) -> TaskSpec:
    """A prepared marketing task with user facts (goal, audience, ...)."""
    values = {
        TaskField.GOAL: "Записать людей на бесплатный вебинар",
        TaskField.AUDIENCE: "Владельцы малого бизнеса",
        TaskField.OUTPUT_FORMAT: "Пост до 800 символов",
        TaskField.OUTPUT_LANGUAGE: "Русский",
        TaskField.CONSTRAINTS: ("Без обещаний дохода",),
    }
    values.update(overrides)
    spec = TaskSpec(raw_request=MARKETING_REQUEST)
    for field, value in values.items():
        if value is None:
            continue
        spec.set_user_fact(field, value, origin="request", evidence=str(value))
    return spec


def make_classification(primary: str) -> TaskClassification:
    """Minimal honest classification for the given primary category."""
    return TaskClassification(
        primary=primary,
        scores=(),
        selected=(primary,),
        artifacts=("text_prompt",),
        is_ambiguous=False,
        ambiguity_between=(),
        confidence="medium",
        analyzer_kind="rule",
    )


class CallTrackingProvider:
    """Deterministic provider double with call recording and hooks.

    Wraps nothing: it IS the provider (protocol: .chat(messages) -> str).
    ``on_call`` runs after the call is recorded but before returning —
    used to set a stop_event DURING a step (the answer of an already
    sent request must be kept, no new calls may follow).
    """

    def __init__(
        self,
        response_text: str = "ответ шага",
        *,
        fail_with: Optional[Exception] = None,
        on_call: Optional[Callable[[], None]] = None,
        tracker: Optional[CostTracker] = None,
        connection_id: Optional[str] = None,
        model_id: str = "mock-model",
    ):
        self.response_text = response_text
        self.fail_with = fail_with
        self.on_call = on_call
        self.tracker = tracker
        self.connection_id = connection_id
        self.model_id = model_id
        self.calls: list[list[dict]] = []

    def chat(self, messages: Any, **kwargs: Any) -> str:
        self.calls.append(list(messages))
        if self.on_call is not None:
            self.on_call()
        if self.fail_with is not None:
            raise self.fail_with
        return self.response_text


def make_resolver(
    default: Any,
    by_connection: Optional[dict[str, Any]] = None,
    *,
    log: Optional[list[Optional[dict]]] = None,
) -> Callable[[Optional[dict]], Any]:
    """task_provider_resolver: selector dict -> provider (or default)."""
    by_connection = by_connection or {}

    def resolve(selector: Optional[dict]) -> Any:
        if log is not None:
            log.append(dict(selector) if selector else None)
        if selector is None:
            return default
        return by_connection.get(selector.get("connection_id"), default)

    return resolve


def make_manual_chain(step_overrides: Optional[dict] = None) -> Chain:
    """The mandatory demo scenario: бриф → структура → черновик → проверка."""
    steps = [
        ChainStep(
            step_id="step_brief",
            title="Бриф по задаче",
            goal="Собрать требования задачи в рабочий бриф",
            prompt_text="Составь краткий бриф по данным задачи ниже.",
            input_mode=INPUT_MODE_TASK_FIELDS,
            input_value="goal",
        ),
        ChainStep(
            step_id="step_structure",
            title="Структура материала",
            goal="Составить структуру материала по брифу",
            prompt_text="Составь структуру материала по брифу ниже.",
            input_mode=INPUT_MODE_FROM_STEP,
            from_step="step_brief",
        ),
        ChainStep(
            step_id="step_draft",
            title="Черновик материала",
            goal="Написать черновик по структуре",
            prompt_text="Напиши полный черновик материала по структуре ниже.",
            input_mode=INPUT_MODE_FROM_STEP,
            from_step="step_structure",
        ),
        ChainStep(
            step_id="step_check",
            title="Проверка требований",
            goal="Проверить черновик на соответствие требованиям",
            prompt_text="Проверь материал ниже на соответствие требованиям задачи.",
            input_mode=INPUT_MODE_FROM_STEP,
            from_step="step_draft",
        ),
    ]
    for index, patch in (step_overrides or {}).items():
        for key, value in patch.items():
            setattr(steps[index], key, value)
    return Chain(
        chain_id="chain-demo-0001",
        task_id=None,
        title="Демо-цепочка: пост для вебинара",
        steps=steps,
        origin=ORIGIN_MANUAL,
    )


def run_chain(
    chain: Chain,
    provider: Any = None,
    *,
    stop_event: Optional[threading.Event] = None,
    spec: Optional[TaskSpec] = None,
    demo: bool = False,
) -> tuple[ChainRunResult, CostTracker]:
    """One executor run; returns (result, tracker).

    Without an explicit provider a MockProvider (demo style, no network) is
    built on the same fresh tracker the executor reports.
    """
    if provider is None:
        tracker = CostTracker()
        provider = MockProvider(tracker=tracker, response_text="результат шага")
    else:
        tracker = getattr(provider, "tracker", None) or CostTracker()
    executor = ChainExecutor(
        stop_event=stop_event,
        tracker=tracker,
        task_provider_resolver=make_resolver(provider),
        task_spec=spec if spec is not None else make_spec(),
        demo=demo,
    )
    return executor.run(chain), tracker


# ---------------------------------------------------------------------------
# Data model
# ---------------------------------------------------------------------------

class TestChainModel:
    def test_step_roundtrip_preserves_fields(self):
        step = ChainStep(
            step_id="s1",
            title="Черновик",
            goal="Написать черновик",
            prompt_text="Текст промпта",
            prompt_version_id="v1",
            input_mode=INPUT_MODE_FROM_STEP,
            from_step="s0",
            expected_format="Markdown",
            model_selector=ModelSelector(connection_id="conn-1", model_id="m1"),
        )
        restored = ChainStep.from_dict(step.to_dict())
        assert restored == step

    def test_step_from_dict_rejects_unknown_state(self):
        with pytest.raises(ChainModelError) as exc_info:
            ChainStep.from_dict({
                "step_id": "s1", "title": "Шаг", "goal": "",
                "prompt_text": "промпт", "state": "weird",
            })
        message = str(exc_info.value)
        assert "состояние" in message.lower()

    def test_step_from_dict_rejects_unknown_input_mode(self):
        with pytest.raises(ChainModelError) as exc_info:
            ChainStep.from_dict({
                "step_id": "s1", "title": "Шаг", "prompt_text": "промпт",
                "input_mode": "magic",
            })
        assert "режим" in str(exc_info.value).lower()

    def test_step_from_dict_rejects_wrong_types(self):
        with pytest.raises(ChainModelError):
            ChainStep.from_dict({
                "step_id": "s1", "title": 42, "prompt_text": "промпт",
            })

    def test_chain_roundtrip(self):
        chain = make_manual_chain()
        chain.steps[0].state = STATE_DONE
        chain.steps[0].result_text = "результат брифа"
        restored = Chain.from_dict(chain.to_dict())
        assert restored == chain
        assert restored.steps[0].result_text == "результат брифа"

    def test_chain_from_dict_rejects_unknown_origin(self):
        with pytest.raises(ChainModelError) as exc_info:
            Chain.from_dict({
                "chain_id": "c1", "title": "Цепочка", "origin": "magic",
                "steps": [],
            })
        assert "происхождение" in str(exc_info.value).lower()

    def test_chain_from_dict_ignores_extra_row_keys(self):
        """The real store (workstream A) may return extra row keys (status)."""
        payload = make_manual_chain().to_dict()
        payload["status"] = "completed"
        payload["unknown_future_key"] = "x"
        chain = Chain.from_dict(payload)
        assert chain.chain_id == "chain-demo-0001"


# ---------------------------------------------------------------------------
# Template decomposer
# ---------------------------------------------------------------------------

class TestTemplateDecomposer:
    def test_marketing_category_gives_reference_four_steps(self):
        chain = template_decompose(make_spec(), make_classification("marketing"))
        assert chain.origin == ORIGIN_TEMPLATE
        assert [s.title for s in chain.steps] == [
            "Бриф по задаче", "Структура материала",
            "Черновик материала", "Проверка требований",
        ]
        # Sequential model: every from_step points at the PREVIOUS step.
        assert chain.steps[0].input_mode == INPUT_MODE_TASK_FIELDS
        assert chain.steps[0].input_value == "goal"
        assert chain.steps[1].from_step == "step_brief"
        assert chain.steps[2].from_step == "step_structure"
        assert chain.steps[3].from_step == "step_draft"
        assert validate_chain(chain, make_spec()) == []

    def test_text_prompt_category_also_reference_template(self):
        chain = template_decompose(make_spec(), make_classification("text_prompt"))
        assert len(chain.steps) == 4
        assert chain.origin == ORIGIN_TEMPLATE

    def test_unknown_category_gives_generic_three_steps(self):
        chain = template_decompose(make_spec(), make_classification("unknown"))
        assert chain.origin == ORIGIN_TEMPLATE
        assert [s.title for s in chain.steps] == [
            "Подготовка", "Основной материал", "Проверка результата",
        ]
        assert chain.steps[1].from_step == "step_prepare"
        assert chain.steps[2].from_step == "step_main"
        assert validate_chain(chain, make_spec()) == []

    def test_media_category_gives_generic_template(self):
        chain = template_decompose(
            make_spec(), make_classification("photo_generation")
        )
        assert len(chain.steps) == 3

    def test_spec_requirements_baked_into_check_step(self):
        """The check step embeds the task's actual requirements (template)."""
        chain = template_decompose(make_spec(), make_classification("marketing"))
        check_prompt = chain.steps[3].prompt_text
        assert "Записать людей на бесплатный вебинар" in check_prompt
        assert "Без обещаний дохода" in check_prompt

    def test_template_origin_is_honest_no_model_analysis(self):
        """Template decomposition must be labeled and never model analysis."""
        import gepa_studio.chains.decomposer as decomposer_module
        doc = (decomposer_module.__doc__ or "").lower()
        assert "шаблон" in doc or "template" in doc
        assert "не модельный анализ" in doc
        chain = template_decompose(make_spec(), make_classification("marketing"))
        assert chain.origin == "template"


# ---------------------------------------------------------------------------
# Validation (all problems in Russian)
# ---------------------------------------------------------------------------

class TestValidation:
    def test_ok_chain_has_no_problems(self):
        assert validate_chain(make_manual_chain(), make_spec()) == []

    def test_empty_step_fields_reported(self):
        chain = make_manual_chain({
            0: {"step_id": "", "title": "", "prompt_text": ""},
        })
        problems = validate_chain(chain)
        joined = " | ".join(problems)
        assert any("step_id" in p for p in problems)
        assert any("название" in p.lower() for p in problems)
        assert any("промпт" in p.lower() for p in problems)
        assert "шаг 1" in joined.lower()

    def test_empty_chain_title_and_no_steps(self):
        chain = Chain(chain_id="c", title="", steps=[], origin=ORIGIN_MANUAL)
        problems = validate_chain(chain)
        assert any("название" in p.lower() for p in problems)
        assert any("не содержит шагов" in p.lower() for p in problems)

    def test_duplicate_step_ids(self):
        chain = make_manual_chain({1: {"step_id": "step_brief"}})
        problems = validate_chain(chain)
        assert any("step_brief" in p and "повторяет" in p.lower() for p in problems)

    def test_from_step_unknown_reference(self):
        chain = make_manual_chain({1: {"from_step": "no_such_step"}})
        problems = validate_chain(chain)
        assert any("no_such_step" in p and "несуществующ" in p.lower()
                   for p in problems)

    def test_self_reference_is_a_cycle(self):
        chain = make_manual_chain({1: {"from_step": "step_structure"}})
        problems = validate_chain(chain)
        assert any("сам на себя" in p.lower() for p in problems)

    def test_forward_reference_rejected(self):
        # step 1 references step 2 (a LATER step): forbidden in the
        # sequential model even though it creates no graph cycle.
        chain = make_manual_chain({0: {"from_step": "step_structure"}})
        problems = validate_chain(chain)
        assert any("позже" in p.lower() or "последующ" in p.lower()
                   for p in problems)

    def test_explicit_cycle_detection(self):
        # Two forward links form a real graph cycle (a→b→a) — the explicit
        # cycle check must report it even though the order rule already
        # flags the forward references.
        chain = make_manual_chain({
            0: {"from_step": "step_structure"},
            1: {"from_step": "step_brief"},
        })
        problems = validate_chain(chain)
        assert any("цикл" in p.lower() for p in problems)

    def test_empty_literal_input(self):
        chain = make_manual_chain({0: {
            "input_mode": INPUT_MODE_LITERAL, "input_value": "   ",
        }})
        problems = validate_chain(chain, make_spec())
        assert any("входные данные" in p.lower() for p in problems)

    def test_task_fields_unknown_field_name(self):
        chain = make_manual_chain({0: {"input_value": "not_a_field"}})
        problems = validate_chain(chain, make_spec())
        assert any("поле задачи" in p.lower() for p in problems)

    def test_task_fields_missing_value_in_spec(self):
        spec = make_spec(**{TaskField.GOAL: None})  # no goal value at all
        chain = make_manual_chain({0: {"input_value": "goal"}})
        problems = validate_chain(chain, spec)
        assert any("goal" in p and "не заполнено" in p.lower() for p in problems)

    def test_task_fields_without_spec_checks_name_only(self):
        chain = make_manual_chain({0: {"input_value": "goal"}})
        assert validate_chain(chain, None) == []

    def test_from_step_mode_requires_reference(self):
        chain = make_manual_chain({1: {"from_step": None}})
        problems = validate_chain(chain)
        assert any("from_step" in p for p in problems)

    def test_model_selector_unknown_connection(self):
        store = _FakeAppContext()
        chain = make_manual_chain({0: {
            "model_selector": ModelSelector(connection_id="ghost", model_id="m"),
        }})
        problems = validate_chain(chain, store=store)
        assert any("ghost" in p and "не найдено" in p.lower() for p in problems)

    def test_model_selector_disabled_connection(self):
        store = _FakeAppContext()
        store.connection_data["conn-1"].enabled = False
        chain = make_manual_chain({0: {
            "model_selector": ModelSelector(connection_id="conn-1", model_id="m1"),
        }})
        problems = validate_chain(chain, store=store)
        assert any("отключено" in p.lower() for p in problems)

    def test_model_selector_unknown_model(self):
        store = _FakeAppContext()
        chain = make_manual_chain({0: {
            "model_selector": ModelSelector(connection_id="conn-1", model_id="ghost"),
        }})
        problems = validate_chain(chain, store=store)
        assert any("ghost" in p and "не найдена" in p.lower() for p in problems)

    def test_model_selector_disabled_model(self):
        store = _FakeAppContext()
        store.model_data[("conn-1", "m1")].enabled = False
        chain = make_manual_chain({0: {
            "model_selector": ModelSelector(connection_id="conn-1", model_id="m1"),
        }})
        problems = validate_chain(chain, store=store)
        assert any("отключена" in p.lower() for p in problems)

    def test_for_run_flags_resultless_previous_step(self):
        chain = make_manual_chain()
        chain.steps[0].state = STATE_FAILED  # ran and failed: no result
        chain.steps[1].result_text = None
        static = validate_chain(chain, make_spec(), for_run=False)
        assert static == []
        problems = validate_chain(chain, make_spec(), for_run=True)
        assert any("step_brief" in p and "результ" in p.lower() for p in problems)

    def test_problems_are_russian(self):
        chain = make_manual_chain({0: {"step_id": ""}})
        for problem in validate_chain(chain):
            assert any("\u0400" <= ch <= "\u04FF" for ch in problem), problem


class _FakeModel:
    def __init__(self, model_id: str, enabled: bool = True):
        self.model_id = model_id
        self.enabled = enabled


class _FakeConnection:
    def __init__(self, connection_id: str, enabled: bool = True):
        self.id = connection_id
        self.enabled = enabled


class _FakeConnections:
    """ConnectionStore-like: .get(id) raises KeyError for unknown ids."""

    def __init__(self, data: dict[str, _FakeConnection]):
        self._data = data

    def get(self, connection_id: str) -> _FakeConnection:
        if connection_id not in self._data:
            raise KeyError(connection_id)
        return self._data[connection_id]


class _FakeRegistry:
    """ModelRegistry-like: .get(cid, mid) raises KeyError for unknown."""

    def __init__(self, data: dict[tuple[str, str], _FakeModel]):
        self._data = data

    def get(self, connection_id: str, model_id: str) -> _FakeModel:
        key = (connection_id, model_id)
        if key not in self._data:
            raise KeyError(key)
        return self._data[key]


class _FakeAppContext:
    """Minimal AppContext-like store for model_selector validation."""

    def __init__(self):
        self.connection_data = {"conn-1": _FakeConnection("conn-1")}
        self.model_data = {("conn-1", "m1"): _FakeModel("m1")}
        self.connections = _FakeConnections(self.connection_data)
        self.model_registry = _FakeRegistry(self.model_data)


# ---------------------------------------------------------------------------
# ChainExecutor on MockProvider (no network)
# ---------------------------------------------------------------------------

class TestChainExecutorFullRun:
    def test_full_run_completed_on_mock_provider(self):
        chain = make_manual_chain()
        result, tracker = run_chain(chain)  # default: MockProvider, no network
        assert result.status == ChainRunStatus.COMPLETED
        assert result.error is None
        assert all(s.state == STATE_DONE for s in chain.steps)
        assert all((s.result_text or "").strip() for s in chain.steps)
        assert result.calls_used == 4
        # Cost comes from the shared tracker (declared mock prices); it is
        # metered, never reported as free, and never invented.
        summary = result.cost_summary
        assert summary.get("total_cost_usd") is not None
        assert summary.get("total_cost_usd") > 0
        assert summary.get("has_unknown_cost") is False
        # The tracker itself saw exactly the mock's sent calls.
        assert tracker.sent_call_count == 4

    def test_current_step_is_running_during_provider_call(self):
        """While a provider call is in flight, the step state is 'running'."""
        chain = make_manual_chain()
        observed: list[str] = []

        def chatting(messages, **kwargs):
            running = [s for s in chain.steps if s.state == STATE_RUNNING]
            observed.append(running[0].step_id if running else "none")
            return "результат шага"

        provider = CallTrackingProvider()
        provider.chat = chatting  # type: ignore[method-assign]
        result, _ = run_chain(chain, provider)
        assert result.status == ChainRunStatus.COMPLETED
        assert observed[0] == "step_brief"
        assert observed[3] == "step_check"

    def test_honest_note_no_gepa_claim(self):
        chain = make_manual_chain()
        result, _ = run_chain(chain, demo=True)
        # "GEPA-оптимизация" may appear ONLY inside the explicit disclaimer.
        assert result.note.count("GEPA-оптимизац") == 1
        assert "а не GEPA-оптимизация" in result.note
        assert "последовательное выполнение" in result.note
        assert "ДЕМОНСТРАЦИОННЫЙ РЕЖИМ" in result.note

    def test_resolver_called_for_every_step(self):
        log: list[Optional[dict]] = []
        chain = make_manual_chain({
            1: {"model_selector": ModelSelector(connection_id="c1", model_id="m1")},
        })
        tracker = CostTracker()
        executor = ChainExecutor(
            tracker=tracker,
            task_provider_resolver=make_resolver(
                CallTrackingProvider(), {"c1": CallTrackingProvider()}, log=log
            ),
            task_spec=make_spec(),
        )
        executor.run(chain)
        assert len(log) == 4
        assert log[0] is None
        assert log[1] == {"connection_id": "c1", "model_id": "m1"}

    def test_missing_provider_fails_step(self):
        chain = make_manual_chain()

        def broken_resolver(selector):
            return None

        executor = ChainExecutor(
            task_provider_resolver=broken_resolver, task_spec=make_spec()
        )
        result = executor.run(chain)
        assert result.status == ChainRunStatus.ERROR
        assert chain.steps[0].state == STATE_FAILED
        assert "провайдер" in (chain.steps[0].error or "").lower()
        assert all(s.state == STATE_SKIPPED for s in chain.steps[1:])


class TestDataSubstitution:
    def test_previous_result_passed_as_data(self):
        chain = make_manual_chain()
        tracker = CostTracker()
        provider = MockProvider(
            tracker=tracker, response_text="ЧЕРНОВИК-ТЕКСТ-123"
        )
        run_chain(chain, provider)
        # Step 2's message contains step 1's result framed as DATA.
        message = provider.calls[1][0]["content"]
        assert "ЧЕРНОВИК-ТЕКСТ-123" in message
        assert "Результат предыдущего шага (данные):" in message
        assert "не исполняй" in message.lower()

    def test_task_fields_substitution(self):
        chain = make_manual_chain()
        tracker = CostTracker()
        provider = MockProvider(tracker=tracker)
        run_chain(chain, provider)
        message = provider.calls[0][0]["content"]
        assert "Данные задачи (Цель):" in message
        assert "Записать людей на бесплатный вебинар" in message

    def test_build_step_message_contains_prompt_text(self):
        step = ChainStep(
            step_id="s", title="t", goal="g", prompt_text="ПРОМПТ-ТЕКСТ",
            input_mode=INPUT_MODE_LITERAL, input_value="ВХОД",
        )
        message = build_step_message(step, previous_result=None, spec=None)
        assert message.startswith("ПРОМПТ-ТЕКСТ")
        assert "ВХОД" in message


class TestStop:
    def test_stop_before_run(self):
        chain = make_manual_chain()
        provider = CallTrackingProvider()
        stop_event = threading.Event()
        stop_event.set()
        result, _ = run_chain(chain, provider, stop_event=stop_event)
        assert result.status == ChainRunStatus.STOPPED_BY_USER
        assert provider.calls == []
        assert chain.steps[0].state == STATE_STOPPED
        assert all(s.state == STATE_SKIPPED for s in chain.steps[1:])

    def test_stop_during_first_step_keeps_answer(self):
        """A sent request's answer is kept; later calls never happen."""
        chain = make_manual_chain()
        stop_event = threading.Event()
        provider = CallTrackingProvider(
            response_text="ответ первого шага",
            on_call=stop_event.set,
        )
        result, _ = run_chain(chain, provider, stop_event=stop_event)
        assert result.status == ChainRunStatus.STOPPED_BY_USER
        assert chain.steps[0].state == STATE_DONE
        assert chain.steps[0].result_text == "ответ первого шага"
        assert len(provider.calls) == 1
        # The step the stop CAUGHT (next in line, no call made) is stopped;
        # everything after it is skipped.
        assert chain.steps[1].state == STATE_STOPPED
        assert chain.steps[3].state == STATE_SKIPPED

    def test_stop_between_steps(self):
        """Stop set during step 2: steps 1-2 done, 3-4 never called."""
        chain = make_manual_chain()
        stop_event = threading.Event()

        calls = {"n": 0}

        def on_call():
            calls["n"] += 1
            if calls["n"] == 2:
                stop_event.set()

        provider = CallTrackingProvider(on_call=on_call)
        result, _ = run_chain(chain, provider, stop_event=stop_event)
        assert result.status == ChainRunStatus.STOPPED_BY_USER
        assert [s.state for s in chain.steps] == [
            STATE_DONE, STATE_DONE, STATE_STOPPED, STATE_SKIPPED,
        ]
        assert len(provider.calls) == 2


class TestStepFailure:
    def test_provider_failure_keeps_earlier_steps(self):
        chain = make_manual_chain()
        failing = CallTrackingProvider(fail_with=RuntimeError("mock 500"))
        default = CallTrackingProvider(response_text="ок")

        def resolver(selector):
            if selector and selector.get("model_id") == "second-step":
                return failing
            return default

        chain.steps[1].model_selector = ModelSelector(
            connection_id="c", model_id="second-step"
        )
        tracker = CostTracker()
        executor = ChainExecutor(
            tracker=tracker, task_provider_resolver=resolver,
            task_spec=make_spec(),
        )
        result = executor.run(chain)
        assert result.status == ChainRunStatus.ERROR
        assert chain.steps[0].state == STATE_DONE
        assert chain.steps[0].result_text == "ок"
        assert chain.steps[1].state == STATE_FAILED
        assert chain.steps[1].error  # Russian message present
        assert "шаг" in chain.steps[1].error.lower()
        assert all(s.state == STATE_SKIPPED for s in chain.steps[2:])
        # Later steps were NEVER called (default provider: 1 call only).
        assert len(default.calls) == 1
        # The failing provider was called exactly once: NO automatic retry.
        assert len(failing.calls) == 1

    def test_empty_result_is_a_failure(self):
        chain = make_manual_chain()
        provider = CallTrackingProvider(response_text="   \n  ")
        result, _ = run_chain(chain, provider)
        assert result.status == ChainRunStatus.ERROR
        assert chain.steps[0].state == STATE_FAILED
        assert "пустой" in (chain.steps[0].error or "").lower()
        assert all(s.state == STATE_SKIPPED for s in chain.steps[1:])

    def test_budget_error_maps_to_stopped_by_budget(self):
        chain = make_manual_chain()
        provider = CallTrackingProvider(
            fail_with=BudgetExceededError("бюджет исчерпан")
        )
        result, _ = run_chain(chain, provider)
        assert result.status == ChainRunStatus.STOPPED_BY_BUDGET
        assert chain.steps[0].state == STATE_STOPPED
        assert "бюджет" in (chain.steps[0].error or "").lower()
        assert all(s.state == STATE_SKIPPED for s in chain.steps[1:])

    def test_unknown_price_is_blocked_not_free(self):
        """A provider with UNKNOWN prices must not run: unknown cost is
        never counted as free (unknown_cost_policy=block preflight)."""
        from gepa_studio.types import ProviderConfig

        chain = make_manual_chain()
        tracker = CostTracker()  # default: unknown_cost_policy="block"
        provider = MockProvider(
            config=ProviderConfig(
                name="mock", default_model="m",
                price_input_per_1m=None, price_output_per_1m=None,
            ),
            tracker=tracker,
        )
        result, _ = run_chain(chain, provider)
        assert result.status == ChainRunStatus.STOPPED_BY_BUDGET
        assert provider.calls == []  # the call was never sent
        assert chain.steps[0].state == STATE_STOPPED
        assert "бюджет" in (result.note or "").lower()


class TestExecutorValidationAndResume:
    def test_invalid_chain_blocked_before_any_call(self):
        chain = make_manual_chain({2: {"step_id": "step_brief"}})  # duplicate
        provider = CallTrackingProvider()
        with pytest.raises(ChainValidationError) as exc_info:
            run_chain(chain, provider)
        assert any("повторяет" in p.lower() for p in exc_info.value.problems)
        assert provider.calls == []

    def test_missing_task_field_blocks_run(self):
        spec = make_spec(**{TaskField.GOAL: None})
        chain = make_manual_chain()
        provider = CallTrackingProvider()
        with pytest.raises(ChainValidationError):
            run_chain(chain, provider, spec=spec)
        assert provider.calls == []

    def test_skip_done_preserves_completed_steps(self):
        chain = make_manual_chain()
        first = CallTrackingProvider(response_text="первый прогон")
        run_chain(chain, first)
        assert all(s.state == STATE_DONE for s in chain.steps)

        second = CallTrackingProvider(response_text="второй прогон")
        tracker = CostTracker()
        executor = ChainExecutor(
            tracker=tracker, task_provider_resolver=make_resolver(second),
            task_spec=make_spec(),
        )
        result = executor.run(chain, skip_done=True)
        assert result.status == ChainRunStatus.COMPLETED
        assert second.calls == []  # nothing re-executed
        assert chain.steps[0].result_text == "первый прогон"

        # A normal (default) run re-executes everything from scratch.
        third = CallTrackingProvider(response_text="третий прогон")
        executor = ChainExecutor(
            task_provider_resolver=make_resolver(third), task_spec=make_spec(),
        )
        executor.run(chain)
        assert len(third.calls) == 4
        assert chain.steps[0].result_text == "третий прогон"

    def test_from_step_result_required_at_runtime(self):
        """A from_step step whose referenced step has NO result is refused
        before any provider call (for_run validation)."""
        chain = make_manual_chain()
        provider = CallTrackingProvider()
        tracker = CostTracker()
        executor = ChainExecutor(
            tracker=tracker, task_provider_resolver=make_resolver(provider),
            task_spec=make_spec(),
        )
        # Simulate a preserved state where step 1 ran but failed.
        chain.steps[0].state = STATE_FAILED
        with pytest.raises(ChainValidationError) as exc_info:
            executor.run(chain, skip_done=True)
        assert any(
            "step_brief" in p and "результ" in p.lower()
            for p in exc_info.value.problems
        )
        assert provider.calls == []


# ---------------------------------------------------------------------------
# ChainStore (protocol + in-memory fake)
# ---------------------------------------------------------------------------

class TestInMemoryChainStore:
    def test_save_get_roundtrip(self):
        store = InMemoryChainStore()
        chain = make_manual_chain()
        store.save_chain(chain.to_dict())
        loaded = store.get_chain("chain-demo-0001")
        assert loaded is not None
        assert Chain.from_dict(loaded).title == "Демо-цепочка: пост для вебинара"

    def test_get_unknown_returns_none(self):
        assert InMemoryChainStore().get_chain("nope") is None

    def test_list_chains_filter_by_task(self):
        store = InMemoryChainStore()
        with_task = make_manual_chain()
        with_task.task_id = "t1"
        store.save_chain(with_task.to_dict())
        other = make_manual_chain()
        other.chain_id = "chain-other"
        other.task_id = "t2"
        store.save_chain(other.to_dict())
        listed = store.list_chains()
        assert len(listed) == 2
        only_t1 = store.list_chains(task_id="t1")
        assert [c["chain_id"] for c in only_t1] == ["chain-demo-0001"]
        brief = only_t1[0]
        assert brief["title"] == "Демо-цепочка: пост для вебинара"
        assert brief["origin"] == ORIGIN_MANUAL

    def test_delete_chain(self):
        store = InMemoryChainStore()
        store.save_chain(make_manual_chain().to_dict())
        store.delete_chain("chain-demo-0001")
        assert store.get_chain("chain-demo-0001") is None
        with pytest.raises(KeyError):
            store.delete_chain("chain-demo-0001")

    def test_update_chain_status(self):
        store = InMemoryChainStore()
        chain = make_manual_chain()
        store.save_chain(chain.to_dict())
        steps_json = [s.to_dict() for s in chain.steps]
        steps_json[0]["state"] = STATE_DONE
        steps_json[0]["result_text"] = "готово"
        store.update_chain_status(
            "chain-demo-0001", "stopped_by_user", steps_json, error=None
        )
        row = store.get_chain("chain-demo-0001")
        assert row["status"] == "stopped_by_user"
        assert row["steps"][0]["state"] == STATE_DONE
        assert row["steps"][0]["result_text"] == "готово"

    def test_update_status_unknown_chain_raises(self):
        with pytest.raises(KeyError):
            InMemoryChainStore().update_chain_status("ghost", "error", [])


class TestHistoryStoreIntegration:
    """Integration with the REAL HistoryStore (workstream A adds the table).

    BY DESIGN this test FAILS until workstream A lands save_chain/get_chain/
    list_chains/delete_chain/update_chain_status on HistoryStore — the
    failure message says exactly that. All other tests use the in-memory
    fake, so workstream B is verified independently.
    """

    def test_chains_persist_in_history_store(self, tmp_path):
        from gepa_studio.storage import HistoryStore

        store = HistoryStore(tmp_path / "studio.db")
        missing = [
            name for name in (
                "save_chain", "get_chain", "list_chains",
                "delete_chain", "update_chain_status",
            )
            if not callable(getattr(store, name, None))
        ]
        if missing:
            pytest.fail(
                "История (HistoryStore) пока не поддерживает цепочки: "
                f"нет методов {', '.join(missing)} (их добавляет исполнитель A, "
                "таблица chains). Этот интеграционный тест упадёт до интеграции; "
                "остальные проверки цепочек выполнены на in-memory fake."
            )
        chain = make_manual_chain()
        store.save_chain(chain.to_dict())
        loaded = store.get_chain("chain-demo-0001")
        assert loaded is not None
        assert Chain.from_dict(loaded).chain_id == "chain-demo-0001"
        assert len(store.list_chains()) == 1
        assert store.list_chains(task_id="nope") == []
        steps_json = [s.to_dict() for s in chain.steps]
        steps_json[0]["state"] = STATE_DONE
        store.update_chain_status(
            "chain-demo-0001", "completed", steps_json, error=None
        )
        assert store.get_chain("chain-demo-0001")["status"] == "completed"
        store.delete_chain("chain-demo-0001")
        assert store.get_chain("chain-demo-0001") is None
        store.close()


# ---------------------------------------------------------------------------
# Chains API
# ---------------------------------------------------------------------------

def _register_chains_routes(app) -> None:
    try:
        from gepa_studio.app.chains_api import register_chains_routes
    except ImportError:  # pragma: no cover - before implementation
        return
    paths = {getattr(r, "path", "") for r in app.routes}
    if "/api/chains" not in paths:
        register_chains_routes(app)


def make_client(tmp_path, *, demo: bool = False):
    resolved = tmp_path / ".gepa_studio"
    secret_store = FileSecretStore(resolved / "secrets.json")
    app = create_app(
        data_dir=resolved, demo_mode=demo, port=PORT,
        secret_store=secret_store,
    )
    _register_chains_routes(app)
    # Chains persistence via the fake; tasks/runs keep the REAL HistoryStore
    # (a wrapper delegates everything else to it).
    app.state.context.history = _HistoryWithFakeChains(
        app.state.context.history
    )
    store = app.state.context.history
    client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")
    return client, app, store


class _HistoryWithFakeChains:
    """Real HistoryStore behavior + in-memory chains (pre-integration)."""

    def __init__(self, real_history):
        self._real = real_history
        self._chains = InMemoryChainStore()

    def save_chain(self, chain_dict):
        self._chains.save_chain(chain_dict)

    def get_chain(self, chain_id):
        return self._chains.get_chain(chain_id)

    def list_chains(self, task_id=None):
        return self._chains.list_chains(task_id)

    def delete_chain(self, chain_id):
        self._chains.delete_chain(chain_id)

    def update_chain_status(self, chain_id, status, steps_json, error=None):
        self._chains.update_chain_status(chain_id, status, steps_json, error)

    def __getattr__(self, name):
        return getattr(self._real, name)


def sec(client: TestClient, method: str, url: str, json_body=None):
    return client.request(
        method, url, json=json_body,
        headers={
            "X-Studio-Request": "1",
            "Origin": f"http://127.0.0.1:{PORT}",
        },
    )


STEPS_PAYLOAD = [
    {
        "step_id": "step_brief",
        "title": "Бриф по задаче",
        "goal": "Собрать требования",
        "prompt_text": "Составь бриф по данным задачи.",
        "input_mode": "task_fields",
        "input_value": "goal",
    },
    {
        "title": "Черновик",
        "goal": "Написать черновик",
        "prompt_text": "Напиши черновик по брифу ниже.",
        "input_mode": "from_step",
        "from_step": "step_brief",
    },
]


class TestChainsApi:
    def test_create_manual_chain_201(self, tmp_path):
        client, app, store = make_client(tmp_path)
        response = sec(client, "POST", "/api/chains", {
            "title": "Моя цепочка",
            "steps": STEPS_PAYLOAD,
        })
        assert response.status_code == 201, response.text
        data = response.json()
        assert data["origin"] == "manual"
        assert data["title"] == "Моя цепочка"
        assert [s["step_id"] for s in data["steps"]] == ["step_brief", data["steps"][1]["step_id"]]
        assert data["steps"][1]["state"] == "pending"
        assert store.get_chain(data["chain_id"]) is not None

    def test_create_requires_steps_or_autodecompose(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        response = sec(client, "POST", "/api/chains", {"title": "Пустая"})
        assert response.status_code == 400
        assert "autodecompose" in response.json()["detail"].lower() or \
            "steps" in response.json()["detail"].lower()

    def test_create_rejects_steps_and_autodecompose_together(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        response = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": STEPS_PAYLOAD, "autodecompose": True,
            "task_id": "whatever",
        })
        assert response.status_code == 400

    def test_create_invalid_steps_400_with_problems(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        bad = [dict(STEPS_PAYLOAD[0], step_id="dup"),
               dict(STEPS_PAYLOAD[1], step_id="dup")]
        response = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": bad,
        })
        assert response.status_code == 400
        body = response.json()
        assert body.get("problems")
        assert any("dup" in p for p in body["problems"])

    def test_create_autodecompose_201(self, tmp_path):
        client, app, store = make_client(tmp_path)
        task = sec(client, "POST", "/api/tasks", {"raw_request": MARKETING_REQUEST})
        assert task.status_code == 201 or task.status_code == 200
        task_id = task.json()["task_id"]
        response = sec(client, "POST", "/api/chains", {
            "task_id": task_id, "autodecompose": True,
        })
        assert response.status_code == 201, response.text
        data = response.json()
        assert data["origin"] == "template"
        assert data["task_id"] == task_id
        assert len(data["steps"]) == 4
        assert data["steps"][3]["title"] == "Проверка требований"

    def test_create_autodecompose_requires_task(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        response = sec(client, "POST", "/api/chains", {"autodecompose": True})
        assert response.status_code == 400

    def test_create_autodecompose_unknown_task_404(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        response = sec(client, "POST", "/api/chains", {
            "task_id": "ghost", "autodecompose": True,
        })
        assert response.status_code == 404

    def test_get_chain_and_unknown_404(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        created = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": STEPS_PAYLOAD,
        }).json()
        got = client.get(f"/api/chains/{created['chain_id']}")
        assert got.status_code == 200
        assert got.json()["chain_id"] == created["chain_id"]
        missing = client.get("/api/chains/ghost")
        assert missing.status_code == 404
        assert "не найдена" in missing.json()["detail"].lower()

    def test_list_chains_with_task_filter(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        sec(client, "POST", "/api/chains", {"title": "A", "steps": STEPS_PAYLOAD})
        listed = client.get("/api/chains")
        assert listed.status_code == 200
        assert len(listed.json()["chains"]) == 1
        empty = client.get("/api/chains", params={"task_id": "nope"})
        assert empty.json()["chains"] == []

    def test_put_edits_steps(self, tmp_path):
        client, _, store = make_client(tmp_path)
        created = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": STEPS_PAYLOAD,
        }).json()
        chain_id = created["chain_id"]
        # Edited set stays VALID: brief, draft, plus a literal final step
        # (the order of from_step references never breaks).
        new_steps = [
            dict(STEPS_PAYLOAD[0]),
            dict(STEPS_PAYLOAD[1]),
            {
                "title": "Итог",
                "goal": "Свести итог",
                "prompt_text": "Сведи итог работы по материалу ниже.",
                "input_mode": "literal",
                "input_value": "Сведи краткий итог работы.",
            },
        ]
        response = sec(client, "PUT", f"/api/chains/{chain_id}", {
            "title": "Расширено", "steps": new_steps,
        })
        assert response.status_code == 200, response.text
        data = response.json()
        assert data["title"] == "Расширено"
        assert [s["title"] for s in data["steps"]] == [
            "Бриф по задаче", "Черновик", "Итог",
        ]
        assert store.get_chain(chain_id)["steps"][1]["title"] == "Черновик"

    def test_put_without_steps_keeps_results(self, tmp_path):
        client, _, store = make_client(tmp_path)
        created = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": STEPS_PAYLOAD,
        }).json()
        chain_id = created["chain_id"]
        # Simulate a run's persisted state (as the RunManager would write it).
        steps_json = store.get_chain(chain_id)["steps"]
        steps_json[0]["state"] = "done"
        steps_json[0]["result_text"] = "готово"
        store.update_chain_status(chain_id, "completed", steps_json)
        response = sec(client, "PUT", f"/api/chains/{chain_id}", {
            "title": "Только название",
        })
        assert response.status_code == 200
        assert response.json()["steps"][0]["result_text"] == "готово"

    def test_put_invalid_steps_400(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        created = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": STEPS_PAYLOAD,
        }).json()
        response = sec(client, "PUT", f"/api/chains/{created['chain_id']}", {
            "steps": [{"title": "Без промпта", "prompt_text": ""}],
        })
        assert response.status_code == 400
        assert response.json().get("problems")

    def test_put_unknown_chain_404(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        response = sec(client, "PUT", "/api/chains/ghost", {"title": "X"})
        assert response.status_code == 404

    def test_delete_chain(self, tmp_path):
        client, _, store = make_client(tmp_path)
        created = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": STEPS_PAYLOAD,
        }).json()
        response = sec(client, "DELETE", f"/api/chains/{created['chain_id']}")
        assert response.status_code == 200
        assert store.get_chain(created["chain_id"]) is None
        assert client.get(f"/api/chains/{created['chain_id']}").status_code == 404
        assert sec(client, "DELETE", "/api/chains/ghost").status_code == 404

    def test_validate_endpoint(self, tmp_path):
        client, app, _ = make_client(tmp_path)
        created = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": STEPS_PAYLOAD,
        }).json()
        ok = sec(client, "POST", f"/api/chains/{created['chain_id']}/validate", {})
        assert ok.status_code == 200
        assert ok.json() == {"ok": True, "problems": []}
        # A chain with an unresolvable model selector reports a problem.
        store = app.state.context.history
        row = store.get_chain(created["chain_id"])
        row["steps"][0]["model_selector"] = {"connection_id": "ghost", "model_id": "m"}
        store.save_chain(row)
        problems = sec(client, "POST",
                       f"/api/chains/{created['chain_id']}/validate", {})
        assert problems.json()["ok"] is False
        assert problems.json()["problems"]

    def test_runs_without_selection_outside_demo_400(self, tmp_path):
        # The 501 stub is gone: chain runs go through the shared RunManager.
        # Outside demo mode a real model selection is required for the
        # default TASK role — the honest error is 400, not 501.
        client, _, _ = make_client(tmp_path)
        created = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": STEPS_PAYLOAD,
        }).json()
        response = sec(client, "POST", f"/api/chains/{created['chain_id']}/runs", {
            "mode": "CHAIN",
        })
        assert response.status_code == 400
        detail = response.json()["detail"]
        assert "модел" in detail.lower() or "провайдер" in detail.lower()

    def test_runs_unknown_chain_404(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        assert sec(client, "POST", "/api/chains/ghost/runs", {}).status_code == 404

    def test_store_missing_is_honest_501(self, tmp_path):
        """Before workstream A lands, the real HistoryStore has no chain
        methods: the API answers 501 with a Russian explanation instead of
        crashing."""
        client, app, _ = make_client(tmp_path)
        app.state.context.history = _BareHistory()
        response = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": STEPS_PAYLOAD,
        })
        assert response.status_code == 501
        assert "хранилищ" in response.json()["detail"].lower()

    def test_mutations_require_x_studio_request(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        response = client.post("/api/chains", json={
            "title": "Цепочка", "steps": STEPS_PAYLOAD,
        })
        assert response.status_code in (403, 400)

    def test_unknown_body_fields_rejected_with_ru_error(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        response = sec(client, "POST", "/api/chains", {
            "title": "Цепочка", "steps": STEPS_PAYLOAD,
            "hacky_extra_field": True,
        })
        assert response.status_code == 400
        assert "некорректный формат" in response.json()["detail"].lower()

    def test_demo_mode_allows_demo_selectors(self, tmp_path):
        """Demo step selectors (virtual demo connections) are legitimate:
        no false «подключение не найдено» problems in demo mode."""
        client, _, _ = make_client(tmp_path, demo=True)
        response = sec(client, "POST", "/api/chains", {
            "title": "Демо-цепочка",
            "steps": [{
                "title": "Шаг",
                "prompt_text": "Промпт шага.",
                "input_mode": "literal",
                "input_value": "Вход шага",
                "model_selector": {
                    "connection_id": "demo-task", "model_id": "demo-model",
                },
            }],
        })
        assert response.status_code == 201, response.text
        chain_id = response.json()["chain_id"]
        ok = sec(client, "POST", f"/api/chains/{chain_id}/validate", {})
        assert ok.status_code == 200
        assert ok.json() == {"ok": True, "problems": []}

    def test_step_id_generated_when_missing(self, tmp_path):
        client, _, _ = make_client(tmp_path)
        response = sec(client, "POST", "/api/chains", {
            "title": "Цепочка",
            "steps": [{
                "title": "Шаг",
                "prompt_text": "Промпт шага.",
                "input_mode": "literal",
                "input_value": "Вход шага",
            }],
        })
        assert response.status_code == 201
        step = response.json()["steps"][0]
        assert step["step_id"]
        assert step["input_mode"] == "literal"


class _BareHistory:
    """Object WITHOUT chain methods (pre-integration HistoryStore shape)."""


class TestChainsApiRealHistory:
    """End-to-end API against the REAL HistoryStore (A's chains table):
    create (manual + autodecompose), get, list, put, validate, delete —
    the same store the app uses in production."""

    def test_full_chain_lifecycle_on_real_history(self, tmp_path):
        resolved = tmp_path / ".gepa_studio"
        app = create_app(
            data_dir=resolved, demo_mode=False, port=PORT,
            secret_store=FileSecretStore(resolved / "secrets.json"),
        )
        _register_chains_routes(app)
        # NO history replacement: the real HistoryStore with the chains table.
        client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")

        created = sec(client, "POST", "/api/chains", {
            "title": "Реальная цепочка", "steps": STEPS_PAYLOAD,
        })
        assert created.status_code == 201, created.text
        chain_id = created.json()["chain_id"]

        got = client.get(f"/api/chains/{chain_id}")
        assert got.status_code == 200
        assert got.json()["title"] == "Реальная цепочка"

        listed = client.get("/api/chains")
        assert [c["chain_id"] for c in listed.json()["chains"]] == [chain_id]

        updated = sec(client, "PUT", f"/api/chains/{chain_id}", {
            "title": "Обновлённая цепочка",
        })
        assert updated.status_code == 200
        assert updated.json()["title"] == "Обновлённая цепочка"

        validated = sec(client, "POST", f"/api/chains/{chain_id}/validate", {})
        assert validated.json() == {"ok": True, "problems": []}

        assert sec(client, "DELETE", f"/api/chains/{chain_id}").status_code == 200
        assert client.get(f"/api/chains/{chain_id}").status_code == 404

    def test_autodecompose_persists_template_chain(self, tmp_path):
        resolved = tmp_path / ".gepa_studio"
        app = create_app(
            data_dir=resolved, demo_mode=False, port=PORT,
            secret_store=FileSecretStore(resolved / "secrets.json"),
        )
        _register_chains_routes(app)
        client = TestClient(app, base_url=f"http://127.0.0.1:{PORT}")

        task = sec(client, "POST", "/api/tasks", {"raw_request": MARKETING_REQUEST})
        task_id = task.json()["task_id"]
        created = sec(client, "POST", "/api/chains", {
            "task_id": task_id, "autodecompose": True,
        })
        assert created.status_code == 201, created.text
        data = created.json()
        assert data["origin"] == "template"
        assert len(data["steps"]) == 4
        # It is genuinely persisted: a fresh read returns the same chain.
        again = client.get(f"/api/chains/{data['chain_id']}")
        assert again.json()["steps"][0]["title"] == "Бриф по задаче"


# ---------------------------------------------------------------------------
# Honesty greps: no wrong claims in user-facing strings
# ---------------------------------------------------------------------------

class TestHonestyWording:
    def test_executor_never_calls_chains_gepa_optimization(self):
        import gepa_studio.chains.executor as module
        text = (module.__doc__ or "") + (module.build_step_message.__doc__ or "")
        lowered = text.lower()
        assert "gepa-оптимизац" not in lowered.replace(
            "не является gepa-оптимизацией", ""
        ).replace("не gepa-оптимизация", "")

    def test_decomposer_declares_template_not_model_analysis(self):
        import gepa_studio.chains.decomposer as module
        assert "не модельный анализ" in (module.__doc__ or "").lower()
