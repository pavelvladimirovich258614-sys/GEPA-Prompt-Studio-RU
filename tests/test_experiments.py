"""Contract A tests: ExperimentRunner (gepa_studio.experiments).

Autonomous: MockProvider doubles only, no network (blocked by conftest).
Checks (contract .dev_contracts.md §3):

- QUICK: no GEPA, no evaluation, draft claim note, zero provider calls even
  when providers are passed;
- PRO: REAL gepa.optimize_anything with MockProvider reflection — the run
  completes, candidates are collected, the spending observable (sent calls)
  stays within the budget, the claim note mentions only TEXT-score changes;
- DEEP: execution of seed vs optimized on the same examples through the
  task provider; "no improvement" is recorded honestly; an improvement is
  detected via the deterministic response criteria;
- stop_event: before start (0 calls) and mid-run (finite calls) ->
  STOPPED_BY_USER;
- budget: BudgetExceededError inside the evaluator (task provider) and
  reflection-provider exhaustion (GEPA swallows reflection-LM errors) ->
  STOPPED_BY_BUDGET with calls not exceeding the limit;
- image/video/audio categories -> UNSUPPORTED with zero provider calls;
- criteria identical for seed and all candidates; evaluations transparent;
- missing provider roles -> honest Russian error;
- run_dir: GEPA artifacts land in a per-run subdirectory of the given dir.
"""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from gepa_studio.experiments import (
    CandidateRecord,
    ExperimentRunner,
    MissingProviderRoleError,
    RunResult,
    RunStatus,
)
from gepa_studio.prompt_gen import PromptGenerator
from gepa_studio.providers.mock import MockProvider
from gepa_studio.task.classify import TaskClassification
from gepa_studio.task.spec import TaskField, TaskSpec
from gepa_studio.types import BudgetConfig


GOAL = "Напиши пост про пользу сна для корпоративного блога"
JUDGE_ANSWER = '{"score": 0.8, "comment": "ответ по существу"}'

#: An imperfect hand-written seed (deliberately below the template quality)
#: so GEPA has room to improve in the PRO/DEEP tests.
IMPERFECT_SEED = "Напиши пост про пользу сна."

#: A reflection-mock proposal that keeps the goal/constraints/format and is
#: long and structured — scores higher on the deterministic text criteria.
IMPROVED_CANDIDATE = (
    f"Ты — копирайтер. Задача: {GOAL}.\n"
    "# Аудитория\nофисные сотрудники 25-40 лет\n"
    "# Ограничения\n- Без обещаний дохода\n- Объём до 200 слов\n"
    "# Формат результата\nТекст поста с абзацами и подзаголовками\n"
    "# Язык результата\nРусский\n"
    + "Подробные требования к структуре, стилю и проверке текста поста. " * 6
)


def make_spec(source=("Исследование сна 2024 года", "Опрос 500 сотрудников", "Статья о режиме дня")) -> TaskSpec:
    spec = TaskSpec(raw_request="Нужен промпт для маркетингового поста про сон")
    spec.set_user_fact(TaskField.GOAL, GOAL, origin="request", evidence="цель")
    spec.set_user_fact(TaskField.AUDIENCE, "офисные сотрудники 25-40 лет", origin="request", evidence="ауд")
    spec.set_user_fact(TaskField.SOURCE_DATA, source, origin="request", evidence="данные")
    spec.set_user_fact(TaskField.CONSTRAINTS, ("Без обещаний дохода", "Объём до 200 слов"),
                       origin="request", evidence="огр")
    spec.set_user_fact(TaskField.OUTPUT_FORMAT, "Текст поста с абзацами и подзаголовками",
                       origin="request", evidence="формат")
    spec.set_user_fact(TaskField.OUTPUT_LANGUAGE, "Русский", origin="request", evidence="язык")
    return spec


def make_classification(artifacts=("text_prompt",), primary="marketing") -> TaskClassification:
    return TaskClassification(
        primary=primary, scores=(), selected=(primary,), artifacts=tuple(artifacts),
        is_ambiguous=False, ambiguity_between=(), confidence="high", analyzer_kind="rule",
    )


class FixedImprovingMock(MockProvider):
    """Reflection double that always proposes the same improved candidate."""

    def _respond(self, messages):
        self.calls.append(list(messages))
        self._maybe_fail()
        self._record_usage(model=self.model, prompt_tokens=50, completion_tokens=20,
                           latency=0.001, success=True)
        return IMPROVED_CANDIDATE


class StructuredTaskMock(MockProvider):
    """Task double: structured answer only when the prompt asks for one."""

    def _respond(self, messages):
        text = messages[-1]["content"]
        self.calls.append(list(messages))
        self._record_usage(model=self.model, prompt_tokens=30, completion_tokens=30,
                           latency=0.001, success=True)
        if "НУМЕРОВАННЫЙ СПИСОК" in text:
            return "1. Пункт один про сон\n2. Пункт два про сон\n3. Пункт три про сон"
        return "Просто ответ без структуры."


class MarkerImprovingMock(MockProvider):
    """Reflection double whose proposal additionally demands a numbered list."""

    def _respond(self, messages):
        self.calls.append(list(messages))
        self._record_usage(model=self.model, prompt_tokens=50, completion_tokens=20,
                           latency=0.001, success=True)
        return IMPROVED_CANDIDATE + "\nТребование к ответу: оформи ответ НУМЕРОВАННЫЙ СПИСОК."


def make_seed() -> str:
    return PromptGenerator().generate(make_spec(), make_classification()).prompt_text


# ---------------------------------------------------------------------------
# QUICK
# ---------------------------------------------------------------------------


class TestQuick:
    def test_quick_returns_draft_without_calls_or_evaluation(self):
        spec, classification = make_spec(), make_classification()
        seed = make_seed()
        task = MockProvider(response_text="не должен вызываться")
        runner = ExperimentRunner(providers={"task": task}, budget=BudgetConfig())
        result = runner.run(spec, classification, seed, "QUICK")

        assert isinstance(result, RunResult)
        assert result.status == RunStatus.COMPLETED
        assert result.mode == "QUICK"
        assert result.seed_prompt_text == seed
        assert result.best_prompt_text == seed
        assert result.candidates == [CandidateRecord(iteration=0, text=seed, score=0.0, source="seed")]
        assert result.criteria == []
        assert result.evaluations == []
        assert result.calls_used == 0
        assert result.error is None
        assert task.tracker.sent_call_count == 0
        # honest claim: draft, improvement not proven
        assert "черновик" in result.claim_note
        assert "не доказано" in result.claim_note

    def test_quick_ignores_extra_providers(self):
        runner = ExperimentRunner(
            providers={"task": MockProvider(), "reflection": MockProvider(),
                       "evaluator": MockProvider()},
            budget=BudgetConfig(),
        )
        result = runner.run(make_spec(), make_classification(), make_seed(), "QUICK")
        assert result.calls_used == 0
        assert result.status == RunStatus.COMPLETED

    def test_quick_demo_note_in_claim(self):
        runner = ExperimentRunner(providers={}, budget=BudgetConfig(), demo=True)
        result = runner.run(make_spec(), make_classification(), make_seed(), "QUICK")
        assert result.demo is True
        assert "ДЕМОНСТРАЦИОННЫЙ РЕЖИМ" in result.claim_note
        assert "не подтверждает качество реальных моделей" in result.claim_note


# ---------------------------------------------------------------------------
# Unsupported categories
# ---------------------------------------------------------------------------


class TestUnsupported:
    @pytest.mark.parametrize(
        ("artifacts", "primary"),
        [
            (("image_prompt",), "photo_generation"),
            (("video_prompt",), "video_generation"),
            (("audio_prompt",), "music"),
            (("text_prompt", "image_prompt"), "reverse_from_photo"),  # multi-label
        ],
    )
    def test_media_categories_refused_with_zero_calls(self, artifacts, primary):
        task = MockProvider(response_text="не должен вызываться")
        judge = MockProvider(response_text="не должен вызываться")
        reflection = MockProvider(response_text="не должен вызываться")
        runner = ExperimentRunner(
            providers={"task": task, "evaluator": judge, "reflection": reflection},
            budget=BudgetConfig(),
        )
        for mode in ("QUICK", "PRO", "DEEP"):
            result = runner.run(make_spec(), make_classification(artifacts, primary),
                                make_seed(), mode)
            assert result.status == RunStatus.UNSUPPORTED
            assert result.calls_used == 0
            assert result.best_prompt_text is None
            assert result.criteria == []
            assert "UNSUPPORTED" in result.claim_note
            assert "не выполнялись (0)" in result.claim_note
        assert task.tracker.sent_call_count == 0
        assert judge.tracker.sent_call_count == 0
        assert reflection.tracker.sent_call_count == 0

    def test_text_categories_are_supported(self):
        runner = ExperimentRunner(providers={}, budget=BudgetConfig())
        result = runner.run(make_spec(), make_classification(), make_seed(), "QUICK")
        assert result.status == RunStatus.COMPLETED


# ---------------------------------------------------------------------------
# PRO
# ---------------------------------------------------------------------------


class TestPro:
    def test_pro_runs_real_gepa_and_collects_candidates(self):
        spec, classification = make_spec(), make_classification()
        reflection = FixedImprovingMock(budget=BudgetConfig(max_calls=100))
        runner = ExperimentRunner(providers={"reflection": reflection}, budget=BudgetConfig())
        result = runner.run(spec, classification, IMPERFECT_SEED, "PRO", max_metric_calls=10)

        assert result.status == RunStatus.COMPLETED
        assert result.run_id
        # seed + at least one GEPA candidate
        assert result.candidates[0].source == "seed"
        assert result.candidates[0].text == IMPERFECT_SEED
        assert len(result.candidates) >= 2
        assert any(c.source == "gepa" for c in result.candidates)
        # the reflection model was actually used through our provider layer
        assert reflection.tracker.sent_call_count >= 1
        assert result.calls_used == reflection.tracker.sent_call_count
        assert result.cost_summary["sent_calls"] == result.calls_used
        # the best candidate improved the TEXT score (deterministic criteria)
        assert result.best_prompt_text is not None
        assert result.metric_calls_used is not None
        best = next(c for c in result.candidates if c.text == result.best_prompt_text)
        assert best.score > result.candidates[0].score

    def test_pro_claim_mentions_text_only(self):
        runner = ExperimentRunner(providers={"reflection": FixedImprovingMock()},
                                  budget=BudgetConfig())
        result = runner.run(make_spec(), make_classification(), IMPERFECT_SEED, "PRO")
        assert "ТЕКСТА промпта" in result.claim_note
        assert "не проверялось" in result.claim_note  # result improvement NOT claimed
        assert "→" in result.claim_note  # X -> Y score change reported

    def test_pro_max_metric_call_budget_bounds_the_run(self):
        """max_metric_calls is GEPA's evaluation budget (checked between
        iterations); the honest spending observable is sent_call_count, hard-
        capped by the reflection provider's own BudgetConfig."""
        reflection = FixedImprovingMock(budget=BudgetConfig(max_calls=10))
        runner = ExperimentRunner(providers={"reflection": reflection}, budget=BudgetConfig())
        result = runner.run(make_spec(), make_classification(), IMPERFECT_SEED, "PRO",
                            max_metric_calls=4)
        assert result.status == RunStatus.COMPLETED
        assert reflection.tracker.sent_call_count <= 10  # provider-level hard cap
        # every GEPA metric call went through OUR evaluator (transparency)
        assert len(result.evaluations) == result.metric_calls_used
        assert result.metric_calls_used < 4 + 5  # small bounded overshoot (GEPA 0.1.4)

    def test_pro_does_not_call_task_or_evaluator_roles(self):
        task = MockProvider(response_text="не должен вызываться")
        judge = MockProvider(response_text="не должен вызываться")
        runner = ExperimentRunner(
            providers={"reflection": FixedImprovingMock(), "task": task, "evaluator": judge},
            budget=BudgetConfig(),
        )
        runner.run(make_spec(), make_classification(), IMPERFECT_SEED, "PRO")
        assert len(task.calls) == 0
        assert len(judge.calls) == 0

    def test_pro_reflection_budget_exhaustion_stopped_by_budget(self):
        """GEPA swallows reflection-LM errors, so the runner detects the
        exhaustion through a wrapping proxy and reports it honestly."""
        reflection = FixedImprovingMock(budget=BudgetConfig(max_calls=1))
        runner = ExperimentRunner(providers={"reflection": reflection}, budget=BudgetConfig())
        result = runner.run(make_spec(), make_classification(), IMPERFECT_SEED, "PRO",
                            max_metric_calls=10)
        assert result.status == RunStatus.STOPPED_BY_BUDGET
        assert reflection.tracker.sent_call_count == 1  # not more than the limit
        assert result.calls_used == 1
        assert "бюджет" in result.claim_note

    def test_pro_without_reflection_role_raises_honest_error(self):
        runner = ExperimentRunner(providers={}, budget=BudgetConfig())
        with pytest.raises(MissingProviderRoleError) as exc_info:
            runner.run(make_spec(), make_classification(), IMPERFECT_SEED, "PRO")
        assert "reflection" in str(exc_info.value)
        assert "PRO" in str(exc_info.value)

    def test_pro_run_dir_gets_per_run_subdirectory(self, tmp_path: Path):
        runner = ExperimentRunner(providers={"reflection": FixedImprovingMock()},
                                  budget=BudgetConfig(), run_dir=tmp_path)
        result = runner.run(make_spec(), make_classification(), IMPERFECT_SEED, "PRO",
                            max_metric_calls=6)
        assert result.status == RunStatus.COMPLETED
        subdirs = [p for p in tmp_path.iterdir() if p.is_dir() and p.name.startswith("run_")]
        assert len(subdirs) == 1  # GEPA state isolated per run
        assert any((subdirs[0] / name).exists() for name in ("gepa_state.bin", "run_log.json"))

    def test_pro_criteria_explicit_and_transparent(self):
        runner = ExperimentRunner(providers={"reflection": FixedImprovingMock()},
                                  budget=BudgetConfig())
        result = runner.run(make_spec(), make_classification(), IMPERFECT_SEED, "PRO",
                            max_metric_calls=8)
        assert result.criteria, "criteria must be reported"
        for criterion in result.criteria:
            assert set(criterion) == {"name", "description", "weight", "check", "kind"}
            assert criterion["kind"] == "deterministic"
            assert criterion["description"]  # Russian description
            assert criterion["weight"] > 0
        names = {c["name"] for c in result.criteria}
        assert "goal_reflected" in names
        assert "no_income_promises" in names
        # every evaluation reports EVERY criterion (identical for all candidates)
        for evaluation in result.evaluations:
            assert set(evaluation["scores"]) == names
            assert 0.0 <= evaluation["total"] <= 1.0
            assert evaluation["kind"] == "deterministic_text"
            assert evaluation["feedback"]


# ---------------------------------------------------------------------------
# DEEP
# ---------------------------------------------------------------------------


def make_deep_providers(task=None, judge=None, reflection=None):
    return {
        "task": task or MockProvider(response_text="Просто ответ без структуры."),
        "evaluator": judge or MockProvider(response_text=JUDGE_ANSWER),
        "reflection": reflection or FixedImprovingMock(budget=BudgetConfig(max_calls=100)),
    }


class TestDeep:
    def test_deep_no_improvement_recorded_honestly(self):
        spec, classification = make_spec(), make_classification()
        providers = make_deep_providers()
        runner = ExperimentRunner(providers=providers, budget=BudgetConfig())
        result = runner.run(spec, classification, make_seed(), "DEEP", max_metric_calls=6)

        assert result.status == RunStatus.COMPLETED
        assert result.comparison is not None
        comparison = result.comparison
        # both prompt versions executed on the SAME examples
        assert len(comparison["examples"]) == 3
        assert comparison["seed"]["executions"] >= 1
        assert comparison["optimized"]["executions"] >= 1
        # the fixed task mock answers identically -> no improvement: honest
        assert comparison["improved"] is False
        assert "Улучшение не зафиксировано" in result.claim_note or "нет" in result.claim_note
        assert result.best_prompt_text is not None

    def test_deep_improvement_detected_on_responses(self):
        spec, classification = make_spec(), make_classification()
        task = StructuredTaskMock()
        judge = MockProvider(response_text=JUDGE_ANSWER)
        reflection = MarkerImprovingMock(budget=BudgetConfig(max_calls=100))
        runner = ExperimentRunner(
            providers={"task": task, "evaluator": judge, "reflection": reflection},
            budget=BudgetConfig(),
        )
        result = runner.run(spec, classification, IMPERFECT_SEED, "DEEP", max_metric_calls=10)

        assert result.status == RunStatus.COMPLETED
        assert result.comparison is not None
        assert result.comparison["improved"] is True
        assert result.comparison["optimized"]["total"] > result.comparison["seed"]["total"]
        # the model criterion is present and labeled
        kinds = {c["name"]: c["kind"] for c in result.criteria}
        assert kinds.get("response_relevant") == "model"
        assert kinds.get("response_nonempty") == "deterministic"
        # the claim may talk about the executed result (DEEP only)
        assert "выполнены на 3 примерах" in result.claim_note
        assert "Результат улучшен" in result.claim_note
        # executions went through the task provider
        assert task.tracker.sent_call_count > 0
        assert judge.tracker.sent_call_count > 0

    def test_deep_evaluations_include_examples_and_responses(self):
        runner = ExperimentRunner(providers=make_deep_providers(), budget=BudgetConfig())
        result = runner.run(make_spec(), make_classification(), make_seed(), "DEEP",
                            max_metric_calls=4)
        assert result.evaluations
        for evaluation in result.evaluations:
            assert evaluation["kind"] == "deep_execution"
            for item in evaluation["examples"]:
                assert item["example"]
                assert item["response"]
                assert set(item["scores"]) == {c["name"] for c in result.criteria}

    def test_deep_task_budget_stop_inside_evaluator(self):
        """BudgetExceededError from the task provider inside the evaluator
        escapes optimize_anything -> STOPPED_BY_BUDGET; the limited provider
        makes no call beyond its max_calls."""
        task = MockProvider(response_text="Ответ.", budget=BudgetConfig(max_calls=2))
        judge = MockProvider(response_text=JUDGE_ANSWER)
        runner = ExperimentRunner(
            providers={"task": task, "evaluator": judge,
                       "reflection": FixedImprovingMock(budget=BudgetConfig(max_calls=100))},
            budget=BudgetConfig(),
        )
        result = runner.run(make_spec(), make_classification(), make_seed(), "DEEP",
                            max_metric_calls=6)
        assert result.status == RunStatus.STOPPED_BY_BUDGET
        assert task.tracker.sent_call_count == 2      # exactly the limit, not one more
        assert judge.tracker.sent_call_count == 2     # judge ran only for executed examples
        # calls_used aggregates ALL roles; the limited provider holds its cap
        assert result.calls_used == 4
        assert result.cost_summary["sent_calls"] == 4
        assert "бюджет" in result.claim_note
        assert result.best_prompt_text is None        # no completed optimization

    def test_deep_without_roles_raises_honest_error(self):
        runner = ExperimentRunner(providers={"reflection": MockProvider()}, budget=BudgetConfig())
        with pytest.raises(MissingProviderRoleError) as exc_info:
            runner.run(make_spec(), make_classification(), make_seed(), "DEEP")
        message = str(exc_info.value)
        for role in ("task", "evaluator"):
            assert role in message


# ---------------------------------------------------------------------------
# Stop (user)
# ---------------------------------------------------------------------------


class TestStop:
    def test_stop_event_before_start_zero_calls(self):
        stop_event = threading.Event()
        stop_event.set()
        reflection = FixedImprovingMock(budget=BudgetConfig(max_calls=100))
        runner = ExperimentRunner(providers={"reflection": reflection},
                                  budget=BudgetConfig(), stop_event=stop_event)
        result = runner.run(make_spec(), make_classification(), IMPERFECT_SEED, "PRO")
        assert result.status == RunStatus.STOPPED_BY_USER
        assert result.calls_used == 0
        assert reflection.tracker.sent_call_count == 0
        assert "остановлен пользователем" in result.claim_note

    def test_stop_event_mid_run_finite_calls(self):
        """The stop is set by the reflection provider itself after its first
        call; the next evaluator call raises RunStopped which must escape
        optimize_anything (raise_on_exception=True)."""
        stop_event = threading.Event()

        class StopAfterFirstReflection(FixedImprovingMock):
            def _respond(self, messages):
                self.calls.append(list(messages))
                self._maybe_fail()
                self._record_usage(model=self.model, prompt_tokens=50,
                                   completion_tokens=20, latency=0.001, success=True)
                stop_event.set()
                return IMPROVED_CANDIDATE

        reflection = StopAfterFirstReflection(budget=BudgetConfig(max_calls=100))
        runner = ExperimentRunner(providers={"reflection": reflection},
                                  budget=BudgetConfig(), stop_event=stop_event)
        result = runner.run(make_spec(), make_classification(), IMPERFECT_SEED, "PRO",
                            max_metric_calls=10)

        assert result.status == RunStatus.STOPPED_BY_USER
        assert result.error is None
        assert reflection.tracker.sent_call_count == 1  # finite: exactly the calls made
        assert result.calls_used == 1
        assert result.best_prompt_text is None
        assert result.evaluations  # partial evaluations preserved
        assert result.candidates  # partial candidates preserved
        assert "остановлен пользователем" in result.claim_note

    def test_stop_event_deep_mid_run(self):
        """The stop is set by the task provider DURING example 1; after the
        answer returns, NO new provider call happens (the judge is not
        called — contract .dev_contracts2.md #2; the old expectation of a
        judge call here encoded the fixed defect), the answer is kept as a
        partial result and the run ends STOPPED_BY_USER."""
        stop_event = threading.Event()

        class StopAfterFirstTask(StructuredTaskMock):
            def _respond(self, messages):
                stop_event.set()
                return super()._respond(messages)

        task = StopAfterFirstTask()
        judge = MockProvider(response_text=JUDGE_ANSWER)
        providers = {"task": task, "evaluator": judge,
                     "reflection": FixedImprovingMock(budget=BudgetConfig(max_calls=100))}
        runner = ExperimentRunner(providers=providers, budget=BudgetConfig(),
                                  stop_event=stop_event)
        result = runner.run(make_spec(), make_classification(), make_seed(), "DEEP",
                            max_metric_calls=6)
        assert result.status == RunStatus.STOPPED_BY_USER
        # one example executed (task only); the judge is NOT called after
        # the stop was set inside the task chat (no superfluous call)
        assert task.tracker.sent_call_count == 1
        assert judge.tracker.sent_call_count == 0
        assert result.calls_used == 1
        # the answer of the already-sent request is kept as a partial result
        assert result.evaluations
        assert result.evaluations[0].get("partial") is True
        assert result.comparison is None
        assert "остановлен пользователем" in result.claim_note


# ---------------------------------------------------------------------------
# Validation and demo
# ---------------------------------------------------------------------------


class TestValidation:
    def test_invalid_mode_raises(self):
        runner = ExperimentRunner(providers={}, budget=BudgetConfig())
        with pytest.raises(ValueError) as exc_info:
            runner.run(make_spec(), make_classification(), make_seed(), "MEGA")
        assert "Неподдерживаемый режим" in str(exc_info.value)

    def test_empty_seed_raises(self):
        runner = ExperimentRunner(providers={}, budget=BudgetConfig())
        with pytest.raises(ValueError):
            runner.run(make_spec(), make_classification(), "   ", "QUICK")

    def test_mode_is_case_insensitive(self):
        runner = ExperimentRunner(providers={"reflection": FixedImprovingMock()},
                                  budget=BudgetConfig())
        result = runner.run(make_spec(), make_classification(), IMPERFECT_SEED, "pro")
        assert result.mode == "PRO"

    def test_demo_note_in_every_completed_run(self):
        runner = ExperimentRunner(providers=make_deep_providers(), budget=BudgetConfig(),
                                  demo=True)
        result = runner.run(make_spec(), make_classification(), make_seed(), "DEEP",
                            max_metric_calls=4)
        assert result.demo is True
        assert ("ДЕМОНСТРАЦИОННЫЙ РЕЖИМ: подменённые модели; результат не "
                "подтверждает качество реальных моделей") in result.claim_note

    def test_cost_summary_includes_budget_declaration(self):
        budget = BudgetConfig(max_cost_usd=1.0, max_calls=50)
        runner = ExperimentRunner(providers=make_deep_providers(), budget=budget)
        result = runner.run(make_spec(), make_classification(), make_seed(), "DEEP",
                            max_metric_calls=4)
        assert result.cost_summary["budget"]["max_cost_usd"] == 1.0
        assert result.cost_summary["budget"]["max_calls"] == 50
        assert result.cost_summary["sent_calls"] == result.calls_used
        assert result.cost_summary["has_unknown_cost"] is False
