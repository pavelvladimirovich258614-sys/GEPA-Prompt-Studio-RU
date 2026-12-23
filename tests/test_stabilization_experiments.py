"""Stabilization block 2 (contract .dev_contracts2.md): defects 2 and 3 of
gepa_studio.experiments.

Defect 2 — the user stop must be checked BEFORE EVERY NEW provider call:

- the stop set INSIDE task_provider.chat: after the answer returns, the
  judge (evaluator provider) must NOT be called (counter 0); the answer is
  kept as a partial result (an already-sent request is not announced as
  cancelled); the run ends stopped_by_user with the sent call accounted and
  no further provider calls (reflection included);
- the stop set inside the FIRST judge call of an example: the SECOND judge
  call (next model criterion) must not happen (direct DeepEvaluator with
  two model criteria).

Defect 3 — a malformed judge score must never become a number, let alone
the maximum:

- judge_response strict validation: bool, numeric strings ("0.5", "NaN"),
  NaN/Infinity/-Infinity (json.loads accepts the literals) and out-of-range
  values are ERRORS (no score + Russian "ошибка оценщика: ..."), never 0.0
  or 1.0 and never clamped; only finite int/float in 0..1 pass;
- a judge error must not confirm an improvement: the model criterion is
  None, the evaluation/comparison/claim_note carry "оценка частично не
  удалась — улучшение не доказано", and "Результат улучшен" is not claimed.

Reproductions must fail on the pre-fix HEAD for the defect reasons.
_judge_parts normalizes judge_response output across the pre-fix tuple API
and the fixed JudgeResult API, so pre-fix runs fail on the ASSERTIONS below
(the defect itself), not on an import error.
"""

from __future__ import annotations

import threading

import pytest

from gepa_studio.experiments import (
    Criterion,
    DeepEvaluator,
    ExperimentRunner,
    RunStatus,
    RunStopped,
    build_deep_criteria,
)
from gepa_studio.experiments import evaluators as evaluators_module
from gepa_studio.experiments.criteria import weighted_total
from gepa_studio.experiments.evaluators import judge_response
from gepa_studio.providers.mock import MockProvider
from gepa_studio.task.classify import TaskClassification
from gepa_studio.task.spec import TaskField, TaskSpec
from gepa_studio.types import BudgetConfig


GOAL = "Напиши пост про пользу сна для корпоративного блога"
SEED = "Напиши пост про пользу сна."
JUDGE_OK = '{"score": 0.75, "comment": "ответ по существу"}'
STOPPED_RESPONSE = "Ответ получен уже после установки остановки."
PLAIN_ANSWER = "Просто ответ без структуры, без списков и заголовков."
MARKER = "\nТребование к ответу: оформи ответ НУМЕРОВАННЫЙ СПИСОК."


def make_spec() -> TaskSpec:
    spec = TaskSpec(raw_request="Нужен промпт для маркетингового поста про сон")
    spec.set_user_fact(TaskField.GOAL, GOAL, origin="request", evidence="цель")
    spec.set_user_fact(
        TaskField.SOURCE_DATA,
        ("Исследование сна 2024 года", "Опрос 500 сотрудников", "Статья о режиме дня"),
        origin="request", evidence="данные",
    )
    spec.set_user_fact(TaskField.CONSTRAINTS, ("Без обещаний дохода",),
                       origin="request", evidence="огр")
    return spec


def make_classification() -> TaskClassification:
    return TaskClassification(
        primary="marketing", scores=(), selected=("marketing",),
        artifacts=("text_prompt",), is_ambiguous=False, ambiguity_between=(),
        confidence="high", analyzer_kind="rule",
    )


def _judge_parts(result):
    """(score, comment, error) out of a judge_response result.

    Supports both the pre-fix tuple API (score, comment) and the fixed
    JudgeResult API (score, comment, error): pre-fix code then fails on the
    assertions of the tests below (the defect), not on an import error.
    """
    if hasattr(result, "score"):
        return result.score, result.comment, result.error
    score, comment = result
    return score, comment, None


class ListSink:
    """EvaluationSink collecting records into a list."""

    def __init__(self) -> None:
        self.records: list[dict] = []

    def record(self, record: dict) -> None:
        self.records.append(record)


class PlainTaskMock(MockProvider):
    """Task double: a non-empty UNSTRUCTURED answer (the deterministic
    criteria alone stay below 1.0, so a hidden 1.0 would be visible)."""

    def _respond(self, messages):
        self.calls.append(list(messages))
        self._record_usage(model=self.model, prompt_tokens=30, completion_tokens=30,
                           latency=0.001, success=True)
        return PLAIN_ANSWER


class StructuredTaskMock(MockProvider):
    """Task double: a numbered list only when the prompt asks for one."""

    def _respond(self, messages):
        text = messages[-1]["content"]
        self.calls.append(list(messages))
        self._record_usage(model=self.model, prompt_tokens=30, completion_tokens=30,
                           latency=0.001, success=True)
        if "НУМЕРОВАННЫЙ СПИСОК" in text:
            return "1. Пункт один про сон\n2. Пункт два про сон\n3. Пункт три про сон"
        return "Просто ответ без структуры."


class MarkerReflectionMock(MockProvider):
    """Reflection double: proposes the seed text plus the structure marker."""

    def _respond(self, messages):
        self.calls.append(list(messages))
        self._record_usage(model=self.model, prompt_tokens=50, completion_tokens=20,
                           latency=0.001, success=True)
        return SEED + MARKER


class JudgeFailsForUnstructured(MockProvider):
    """Judge double: a broken answer while judging UNSTRUCTURED model
    responses (the seed's outputs), a valid strict-JSON answer for the
    structured ones (deterministic, response-based; the judge message does
    not contain the candidate prompt, only the answer)."""

    def _respond(self, messages):
        self.calls.append(list(messages))
        self._record_usage(model=self.model, prompt_tokens=10, completion_tokens=5,
                           latency=0.001, success=True)
        if "1. Пункт один про сон" not in messages[-1]["content"]:
            return "ответ оценщика не в формате JSON"
        return JUDGE_OK


# ---------------------------------------------------------------------------
# Defect 2: stop before EVERY new provider call
# ---------------------------------------------------------------------------


class TestStopBetweenProviderCalls:
    def test_stop_inside_task_chat_judge_not_called(self):
        """The mandated reproduction: the stop is set INSIDE task chat; the
        answer returns; the judge provider must NOT be called (counter 0)."""
        stop_event = threading.Event()

        class StopInsideChat(PlainTaskMock):
            def _respond(self, messages):
                stop_event.set()
                self.calls.append(list(messages))
                self._record_usage(model=self.model, prompt_tokens=30,
                                   completion_tokens=30, latency=0.001, success=True)
                return STOPPED_RESPONSE

        task = StopInsideChat()
        judge = MockProvider(response_text=JUDGE_OK)
        reflection = MarkerReflectionMock(budget=BudgetConfig(max_calls=100))
        runner = ExperimentRunner(
            providers={"task": task, "evaluator": judge, "reflection": reflection},
            budget=BudgetConfig(), stop_event=stop_event,
        )
        result = runner.run(make_spec(), make_classification(), SEED, "DEEP",
                            max_metric_calls=6)

        assert result.status == RunStatus.STOPPED_BY_USER
        # THE defect: after the answer returned, no judge call may happen
        assert len(judge.calls) == 0
        assert judge.tracker.sent_call_count == 0
        # no new provider calls at all: reflection was never reached either
        assert reflection.tracker.sent_call_count == 0
        # the already-sent request is accounted, not announced as cancelled
        assert task.tracker.sent_call_count == 1
        assert result.calls_used == 1
        # partial results are preserved: the answer is kept
        assert result.evaluations, "partial results must be preserved"
        record = result.evaluations[0]
        assert record.get("partial") is True
        assert record["examples"][0]["response"] == STOPPED_RESPONSE
        assert "остановлен пользователем" in result.claim_note

    def test_stop_between_judge_calls_second_not_made(self):
        """With two model criteria, a stop set inside the FIRST judge call
        must prevent the SECOND judge call (stop before every new call)."""
        stop_event = threading.Event()

        class StopAfterFirstJudge(MockProvider):
            def _respond(self, messages):
                self.calls.append(list(messages))
                self._record_usage(model=self.model, prompt_tokens=10,
                                   completion_tokens=5, latency=0.001, success=True)
                stop_event.set()
                return JUDGE_OK

        criteria = (
            Criterion(name="response_nonempty", description="Ответ непустой",
                      weight=1, check="длина ответа после очистки >= 20 символов",
                      kind="deterministic"),
            Criterion(name="quality_a", description="Качество А (модельная оценка)",
                      weight=1, check="модельная оценка", kind="model"),
            Criterion(name="quality_b", description="Качество Б (модельная оценка)",
                      weight=1, check="модельная оценка", kind="model"),
        )
        evaluations = ListSink()
        task = PlainTaskMock()
        judge = StopAfterFirstJudge()
        evaluator = DeepEvaluator(
            make_spec(), None, criteria, ("пример входа один",),
            task_provider=task, evaluator_provider=judge,
            stop_event=stop_event, sink=evaluations,
        )
        with pytest.raises(RunStopped):
            evaluator(SEED)
        # the second judge call (quality_b) did not happen
        assert len(judge.calls) == 1
        assert judge.tracker.sent_call_count == 1
        # the first judgement is preserved in the partial record
        assert len(evaluations.records) == 1
        assert evaluations.records[0].get("partial") is True
        assert evaluations.records[0]["examples"][0]["scores"]["quality_a"] == 0.75
        assert evaluations.records[0]["examples"][0]["scores"]["quality_b"] is None

    def test_stop_during_judge_next_example_not_spent(self):
        """The stop set inside the judge call of example 1: example 1 stays
        fully judged and kept in a partial record, example 2 never reaches
        the task provider."""
        stop_event = threading.Event()

        class StopInJudge(MockProvider):
            def _respond(self, messages):
                self.calls.append(list(messages))
                self._record_usage(model=self.model, prompt_tokens=10,
                                   completion_tokens=5, latency=0.001, success=True)
                stop_event.set()
                return JUDGE_OK

        task = PlainTaskMock()
        judge = StopInJudge()
        evaluations = ListSink()
        evaluator = DeepEvaluator(
            make_spec(), None, build_deep_criteria(make_spec()),
            ("пример один", "пример два", "пример три"),
            task_provider=task, evaluator_provider=judge,
            stop_event=stop_event, sink=evaluations,
        )
        with pytest.raises(RunStopped):
            evaluator(SEED)
        assert len(task.calls) == 1   # examples 2-3 never reach the task provider
        assert len(judge.calls) == 1  # example 1 is fully judged
        assert len(evaluations.records) == 1
        record = evaluations.records[0]
        assert record.get("partial") is True
        assert len(record["examples"]) == 1
        assert record["examples"][0]["scores"]["response_relevant"] == 0.75

    def test_stop_inside_judge_response_keeps_task_answer(self, monkeypatch):
        """Race (review F2): the stop slips in BETWEEN DeepEvaluator's own
        check and judge_response's internal check (another thread sets the
        event in the real app). Deterministic model: a wrapper around
        judge_response sets the event right before delegating, so the
        internal _check_stop fires. The already-received task answer must
        still be flushed to the sink (not lost), then RunStopped re-raised."""
        stop_event = threading.Event()
        real_judge_response = evaluators_module.judge_response

        def race_judge_response(evaluator_provider, *, goal, example, response,
                                stop_event=None):
            stop_event.set()
            return real_judge_response(evaluator_provider, goal=goal, example=example,
                                       response=response, stop_event=stop_event)

        monkeypatch.setattr(evaluators_module, "judge_response", race_judge_response)

        task = PlainTaskMock()
        judge = MockProvider(response_text=JUDGE_OK)
        evaluations = ListSink()
        evaluator = DeepEvaluator(
            make_spec(), None, build_deep_criteria(make_spec()),
            ("пример один", "пример два"),
            task_provider=task, evaluator_provider=judge,
            stop_event=stop_event, sink=evaluations,
        )
        with pytest.raises(RunStopped):
            evaluator(SEED)
        assert len(task.calls) == 1           # the task answer WAS received
        assert len(judge.calls) == 0          # the judge provider was never reached
        assert len(evaluations.records) == 1  # the answer is NOT lost from the sink
        record = evaluations.records[0]
        assert record.get("partial") is True
        assert record["examples"][0]["response"] == PLAIN_ANSWER
        assert record["examples"][0]["scores"]["response_relevant"] is None


# ---------------------------------------------------------------------------
# Defect 3: strict judge validation
# ---------------------------------------------------------------------------


class TestJudgeStrictValidation:
    @pytest.mark.parametrize("raw", [
        '{"score": NaN}',            # json.loads accepts the literal
        '{"score": Infinity}',
        '{"score": -Infinity}',
        '{"score": true}',           # bool is not a score
        '{"score": false}',
        '{"score": null}',
        '{"score": "0.5"}',          # numeric strings are rejected
        '{"score": "NaN"}',
        '{"score": "Infinity"}',
        '{"score": 5.0}',            # out of range: ERROR, no clamp
        '{"score": -1.0}',
        '{"score": 42}',
        # Review F1: a valid-JSON huge int passes isinstance(int) but
        # math.isfinite(raw) raises OverflowError ("int too large to convert
        # to float") — must be a judge error, not a crashed run.
        '{"score": ' + "9" * 400 + '}',
        'ответ оценщика вообще не JSON',
    ])
    def test_invalid_score_rejected_as_error(self, raw):
        judge = MockProvider(response_text=raw)
        score, comment, error = _judge_parts(
            judge_response(judge, goal="цель", example="пример", response="ответ модели")
        )
        assert score is None, f"{raw!r} must not become a number"
        assert error is not None and "ошибка оценщика" in error

    @pytest.mark.parametrize(("raw", "expected"), [
        ('{"score": 0}', 0.0),
        ('{"score": 1}', 1.0),
        ('{"score": 0.75}', 0.75),
        ('{"score": 1.0}', 1.0),
        ('{"score": 0.0}', 0.0),
    ])
    def test_valid_score_accepted(self, raw, expected):
        judge = MockProvider(response_text=raw)
        score, comment, error = _judge_parts(
            judge_response(judge, goal="цель", example="пример", response="ответ модели")
        )
        assert error is None
        assert score == expected
        assert comment


# ---------------------------------------------------------------------------
# Defect 3: a judge error must not confirm an improvement
# ---------------------------------------------------------------------------


class TestJudgeErrorPolicy:
    def test_broken_judge_does_not_confirm_improvement(self):
        """The seed is judged by a FAILING judge, the optimized prompt by a
        working one: the run must NOT claim an improvement (the old code
        turned the seed's judge error into 0.0 and 'proved' an improvement)."""
        task = StructuredTaskMock()
        judge = JudgeFailsForUnstructured()
        reflection = MarkerReflectionMock(budget=BudgetConfig(max_calls=100))
        runner = ExperimentRunner(
            providers={"task": task, "evaluator": judge, "reflection": reflection},
            budget=BudgetConfig(),
        )
        result = runner.run(make_spec(), make_classification(), SEED, "DEEP",
                            max_metric_calls=10)
        assert result.status == RunStatus.COMPLETED
        # seed evaluations: the judge error is visible, the model criterion is None
        seed_evals = [e for e in result.evaluations if e["candidate"] == SEED]
        assert seed_evals
        for evaluation in seed_evals:
            assert evaluation.get("judge_errors"), "judge error must be recorded"
            assert "ошибка оценщика" in evaluation["feedback"]
            for item in evaluation["examples"]:
                assert item["scores"]["response_relevant"] is None
                assert "ошибка оценщика" in item["model_errors"]["response_relevant"]
        # the optimized evaluation succeeded
        best_evals = [e for e in result.evaluations if e["candidate"] == result.best_prompt_text]
        assert best_evals
        assert not any(e.get("judge_errors") for e in best_evals)
        # an improvement is NOT claimed on a partially failed evaluation
        assert result.comparison is not None
        assert result.comparison["partial_evaluation"] is True
        assert result.comparison["improved"] is False
        assert "Результат улучшен" not in result.claim_note
        assert "улучшение не доказано" in result.claim_note

    def test_nan_judge_never_gives_max_score(self):
        """'{"score": NaN}' is an error for EVERY judgment: the model
        criterion is None (the old code turned NaN into 1.0 via clamp) and
        candidate scores stay below 1.0."""
        task = PlainTaskMock()
        judge = MockProvider(response_text='{"score": NaN, "comment": "некорректный ответ"}')
        reflection = MarkerReflectionMock(budget=BudgetConfig(max_calls=100))
        runner = ExperimentRunner(
            providers={"task": task, "evaluator": judge, "reflection": reflection},
            budget=BudgetConfig(),
        )
        result = runner.run(make_spec(), make_classification(), SEED, "DEEP",
                            max_metric_calls=6)
        assert result.status == RunStatus.COMPLETED
        assert result.evaluations
        for evaluation in result.evaluations:
            assert evaluation.get("judge_errors")
            for item in evaluation["examples"]:
                assert item["scores"]["response_relevant"] is None
        for candidate in result.candidates:
            assert candidate.score < 1.0
        assert "улучшение не доказано" in result.claim_note

    def test_deep_evaluator_marks_judge_error_and_excludes_criterion(self):
        """Direct DeepEvaluator: a NaN judgment leaves the model criterion
        None (excluded from the total), with the error in the feedback."""
        criteria = build_deep_criteria(make_spec())
        task = PlainTaskMock()
        judge = MockProvider(response_text='{"score": NaN}')
        evaluator = DeepEvaluator(
            make_spec(), None, criteria, ("пример входа один",),
            task_provider=task, evaluator_provider=judge,
        )
        total, side_info = evaluator(SEED)
        assert side_info["criteria_scores"]["response_relevant"] is None
        assert total < 1.0
        assert "ошибка оценщика" in side_info["Feedback"]

    def test_huge_int_judge_does_not_crash_run(self):
        """Review F1: a valid-JSON huge int must be a judge ERROR; the old
        code crashed the whole run (OverflowError from math.isfinite ->
        status=error) instead of reporting it honestly."""
        judge = MockProvider(response_text='{"score": ' + "9" * 400 + '}')
        task = PlainTaskMock()
        reflection = MarkerReflectionMock(budget=BudgetConfig(max_calls=100))
        runner = ExperimentRunner(
            providers={"task": task, "evaluator": judge, "reflection": reflection},
            budget=BudgetConfig(),
        )
        result = runner.run(make_spec(), make_classification(), SEED, "DEEP",
                            max_metric_calls=6)
        assert result.status == RunStatus.COMPLETED  # not "error"
        assert result.evaluations
        for evaluation in result.evaluations:
            assert evaluation.get("judge_errors")
            for item in evaluation["examples"]:
                assert item["scores"]["response_relevant"] is None
        assert result.comparison is not None
        assert result.comparison["improved"] is False
        assert "улучшение не доказано" in result.claim_note


class TestWeightedTotalSemantics:
    """Review F3: a criterion MISSING from the scores dict counts as 0.0
    WITH its weight (as in cea509f and the docstring); an explicit None
    (judge error — no score exists) is EXCLUDED with its weight."""

    def test_missing_key_zero_with_weight_vs_none_excluded(self):
        criteria = (
            Criterion(name="a", description="Критерий А", weight=1,
                      check="проверка", kind="deterministic"),
            Criterion(name="b", description="Критерий Б", weight=3,
                      check="проверка", kind="deterministic"),
        )
        # missing key: 0.0 contribution with its full weight -> (1*1 + 0*3) / 4
        assert weighted_total({"a": 1.0}, criteria) == 0.25
        # explicit None: judge error, excluded with its weight -> 1*1 / 1
        assert weighted_total({"a": 1.0, "b": None}, criteria) == 1.0
