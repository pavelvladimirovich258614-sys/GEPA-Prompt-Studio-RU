"""GEPA evaluator factories for ExperimentRunner (PRO and DEEP).

Verified GEPA 0.1.4 behavior relied upon here:

- With EngineConfig(raise_on_exception=True), an exception raised INSIDE the
  evaluator propagates out of optimize_anything — both on the initial seed
  evaluation and mid-run. RunStopped uses this for user stops.
- Exceptions of the REFLECTION-LM are caught by GEPA ("Per-task reflection
  failed") and do NOT stop the loop — so provider budget exhaustion of the
  reflection model is detected by wrapping the provider (_BudgetWatch) and
  reported by the runner after the fact.

Rules:

- stop_event is checked BEFORE EVERY NEW provider call we make ourselves:
  in DeepEvaluator before each task.chat, after a task answer arrives
  (before any judging), and before each judge call; judge_response checks
  it directly before its own provider call. An already-sent request is
  never announced as cancelled: its answer is kept as a partial result and
  no new calls follow. (Calls made by GEPA itself — the reflection LM —
  are covered by GEPA's own mechanisms.)
- All model calls go ONLY through the injected providers (their budgets).
- Deterministic checks and model-judged scores are kept apart ("kind").
- A malformed judge answer is an ERROR, never a number: judge_response
  returns JudgeResult(score=None, error=...) and the failed criterion is
  excluded from the total (see judge_response / DeepEvaluator).
"""

from __future__ import annotations

import json
import math
import re
from dataclasses import dataclass
from typing import Any, NoReturn, Optional, Protocol, Sequence

from ..task.classify import TaskClassification
from ..task.spec import TaskField, TaskSpec
from .criteria import (
    Criterion,
    contains_normalized,
    has_income_promise,
    has_structure,
    length_score,
    normalize_text,
    phrase_coverage,
    weighted_total,
)

__all__ = [
    "DeepEvaluator",
    "EvaluationSink",
    "JudgeResult",
    "RunStopped",
    "TextEvaluator",
    "build_execution_message",
    "judge_response",
    "make_budget_watch",
    "score_prompt_text",
    "score_response_batch",
]


class RunStopped(RuntimeError):
    """Raised inside the evaluator when stop_event is set.

    Must escape optimize_anything (EngineConfig.raise_on_exception=True);
    ExperimentRunner translates it into STOPPED_BY_USER.
    """


class EvaluationSink(Protocol):
    """Where every evaluation is recorded (transparency of results)."""

    def record(self, record: dict) -> None: ...


def _check_stop(stop_event: Any) -> None:
    if stop_event is not None and stop_event.is_set():
        raise RunStopped("Прогон остановлен пользователем (stop_event)")


# ---------------------------------------------------------------------------
# Budget watch (reflection-LM budget exhaustion is swallowed by GEPA)
# ---------------------------------------------------------------------------


def make_budget_watch(provider: Any) -> Any:
    """Wrap a provider so any BudgetExceededError it raises is remembered.

    GEPA 0.1.4 catches reflection-LM exceptions and continues the loop
    without new candidates; the watch lets the runner report the budget
    exhaustion honestly (STOPPED_BY_BUDGET) after optimize_anything ends.
    """
    from ..types import BudgetExceededError

    class _BudgetWatch:
        """Forwarding proxy that records BudgetExceededError."""

        def __init__(self, inner: Any):
            self._inner = inner
            self.budget_hit: Optional[Exception] = None

        def chat(self, messages: Sequence[dict], **kwargs: Any) -> str:
            try:
                return self._inner.chat(messages, **kwargs)
            except BudgetExceededError as exc:
                self.budget_hit = exc
                raise

        def __getattr__(self, name: str) -> Any:
            return getattr(self._inner, name)

    return _BudgetWatch(provider)


# ---------------------------------------------------------------------------
# PRO: deterministic prompt-text evaluation
# ---------------------------------------------------------------------------


def _goal_score(prompt: str, goal: str) -> float:
    """1.0 when the normalized goal is embedded, else key-word coverage."""
    if contains_normalized(prompt, goal):
        return 1.0
    return phrase_coverage(prompt, goal)


def _format_or_section(prompt: str, value: Optional[str], section_words: tuple[str, ...]) -> float:
    if value and contains_normalized(prompt, value):
        return 1.0
    lowered = normalize_text(prompt)
    if any(word in lowered for word in section_words):
        return 1.0
    return 0.0


def score_prompt_text(
    text: str, spec: TaskSpec, criteria: Sequence[Criterion]
) -> dict[str, float]:
    """Deterministic per-criterion scores of a PROMPT TEXT (PRO)."""
    scores: dict[str, float] = {}
    for criterion in criteria:
        name = criterion.name
        if name == "goal_reflected":
            goal = spec.value(TaskField.GOAL)
            goal_text = goal if isinstance(goal, str) else " ".join(goal or ())
            scores[name] = _goal_score(text, goal_text or "")
        elif name == "constraints_reflected":
            value = spec.value(TaskField.CONSTRAINTS)
            items = value if isinstance(value, tuple) else (value,)  # type: ignore[assignment]
            items = items or ()
            if not items:
                scores[name] = 1.0
            else:
                matched = sum(1 for item in items if contains_normalized(text, item))
                scores[name] = round(matched / len(items), 4)
        elif name == "output_format_specified":
            fmt = spec.value(TaskField.OUTPUT_FORMAT)
            fmt_text = fmt if isinstance(fmt, str) else "; ".join(fmt or ())
            scores[name] = _format_or_section(text, fmt_text, ("формат результата", "формат ответа", "формат:"))
        elif name == "output_language_specified":
            lang = spec.value(TaskField.OUTPUT_LANGUAGE)
            lang_text = lang if isinstance(lang, str) else "; ".join(lang or ())
            scores[name] = _format_or_section(text, lang_text, ("язык результата", "язык ответа", "язык:"))
        elif name == "audience_considered":
            audience = spec.value(TaskField.AUDIENCE)
            audience_text = audience if isinstance(audience, str) else "; ".join(audience or ())
            scores[name] = 1.0 if audience_text and contains_normalized(text, audience_text) else 0.0
        elif name == "no_income_promises":
            scores[name] = 0.0 if has_income_promise(text) else 1.0
        elif name == "structure_present":
            scores[name] = 1.0 if has_structure(text) else 0.0
        elif name == "length_reasonable":
            scores[name] = length_score(text)
        else:  # pragma: no cover - unknown criterion name is a bug
            raise ValueError(f"Unknown text criterion: {name}")
    return scores


class TextEvaluator:
    """Callable for optimize_anything: deterministic text scoring (PRO).

    No model calls inside — the only provider calls of a PRO run come from
    the reflection LM. stop_event is checked on every call.
    """

    def __init__(
        self,
        spec: TaskSpec,
        criteria: Sequence[Criterion],
        *,
        stop_event: Any = None,
        sink: Optional[EvaluationSink] = None,
    ):
        self._spec = spec
        self._criteria = tuple(criteria)
        self._stop_event = stop_event
        self._sink = sink
        self.eval_counter = 0

    def __call__(self, candidate: str) -> tuple[float, dict]:
        _check_stop(self._stop_event)
        self.eval_counter += 1
        scores = score_prompt_text(candidate, self._spec, self._criteria)
        total = weighted_total(scores, self._criteria)
        feedback = self._feedback(scores, total)
        if self._sink is not None:
            self._sink.record({
                "candidate": candidate,
                "eval_index": self.eval_counter,
                "kind": "deterministic_text",
                "scores": dict(scores),
                "total": total,
                "feedback": feedback,
            })
        return total, {"Feedback": feedback, "criteria_scores": dict(scores)}

    def _feedback(self, scores: dict[str, float], total: float) -> str:
        parts = [
            f"{criterion.description}: {scores.get(criterion.name, 0.0):.2f}"
            for criterion in self._criteria
        ]
        return "Детерминированная оценка текста промпта: итог " f"{total:.3f}. " + "; ".join(parts) + "."


# ---------------------------------------------------------------------------
# DEEP: execute prompts on examples, evaluate the answers
# ---------------------------------------------------------------------------


def build_execution_message(prompt_text: str, example: str, index: int, total: int) -> str:
    """One user message: the candidate prompt applied to one example."""
    return (
        f"{prompt_text}\n\n"
        "---\n\n"
        f"Входные данные (пример {index} из {total}):\n{example}\n\n"
        "Выполни задачу по инструкции выше для этих входных данных."
    )


#: Prefix of every judge-failure message (Russian, user-facing): an evaluator
#: error is always distinguishable from a real quality score.
_JUDGE_ERROR_PREFIX = "ошибка оценщика"


@dataclass(frozen=True)
class JudgeResult:
    """Result of one model judgment, with an explicit error signal.

    score is a finite float in [0.0, 1.0] iff the judge succeeded;
    score is None iff the judge FAILED — error then holds the Russian
    reason and comment is empty. An error is never a number: it must not
    be mistaken for a real 0.0 or 1.0 quality score.
    """

    score: Optional[float]
    comment: str
    error: Optional[str] = None


def judge_response(
    evaluator_provider: Any, *, goal: str, example: str, response: str,
    stop_event: Any = None,
) -> JudgeResult:
    """One strict-JSON model judgment of a response (0..1 + comment).

    STRICT score validation (a malformed judgment must never become a
    number, let alone the maximum): only int/float is accepted (bool is an
    error), the value must be finite (json.loads accepts NaN/Infinity
    literals) and inside 0..1 — out-of-range values are an ERROR, never
    clamped; numeric strings ("0.5", "NaN") are an error. Any violation
    yields JudgeResult(score=None, error="ошибка оценщика: ...") — an
    evaluator error is never silently turned into 0.0 or 1.0; the caller
    (DeepEvaluator) excludes the failed criterion from the total and marks
    the run. stop_event is checked directly before the provider call.
    Provider EXCEPTIONS still propagate (budget -> STOPPED_BY_BUDGET,
    others -> run ERROR).
    """
    message = (
        "Ты — строгий оценщик ответов ИИ-модели. Оцени, отвечает ли ответ по существу "
        "на задачу для данных входных данных.\n"
        "Верни СТРОГО JSON-объект без markdown-обёртки: "
        '{"score": число от 0 до 1, "comment": "краткое обоснование на русском"}\n\n'
        f"Задача (цель): {goal or 'не указана'}\n"
        f"Входные данные: {example}\n"
        f"Ответ модели: {response}"
    )
    _check_stop(stop_event)
    answer = evaluator_provider.chat([{"role": "user", "content": message}])
    if not isinstance(answer, str):
        return JudgeResult(None, "", f"{_JUDGE_ERROR_PREFIX}: пустой ответ оценщика")
    stripped = answer.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped).strip()
    try:
        data = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return JudgeResult(None, "", f"{_JUDGE_ERROR_PREFIX}: ответ не в формате JSON")
    if not isinstance(data, dict) or "score" not in data:
        return JudgeResult(None, "", f"{_JUDGE_ERROR_PREFIX}: в JSON нет поля score")
    raw = data["score"]
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        return JudgeResult(
            None, "", f"{_JUDGE_ERROR_PREFIX}: score не число (строки и bool не принимаются)"
        )
    try:
        # A huge JSON int passes isinstance(int) but cannot become a float
        # (OverflowError) — an arithmetic failure is a judge ERROR, never a
        # crashed run.
        value = float(raw)
    except (OverflowError, ValueError, TypeError):
        return JudgeResult(
            None, "",
            f"{_JUDGE_ERROR_PREFIX}: score вне диапазона 0..1 (слишком большое число)",
        )
    if not math.isfinite(value):
        return JudgeResult(
            None, "", f"{_JUDGE_ERROR_PREFIX}: score не конечное число (NaN/Infinity)"
        )
    if value < 0.0 or value > 1.0:
        return JudgeResult(
            None, "", f"{_JUDGE_ERROR_PREFIX}: score вне диапазона 0..1 (получено {value})"
        )
    comment = data.get("comment")
    comment = comment if isinstance(comment, str) and comment.strip() else "без комментария"
    return JudgeResult(value, comment, None)


def score_response_batch(
    response: str, spec: TaskSpec, criteria: Sequence[Criterion],
    model_scores: dict[str, Optional[float]],
) -> dict[str, Optional[float]]:
    """Per-criterion scores of ONE response (deterministic + model results).

    A model criterion keeps None when the judge failed (explicit error
    signal, see JudgeResult) — it is never silently turned into 0.0.
    """
    scores: dict[str, Optional[float]] = {}
    for criterion in criteria:
        name = criterion.name
        if criterion.kind == "model":
            scores[name] = model_scores.get(name)
        elif name == "response_nonempty":
            scores[name] = 1.0 if len(response.strip()) >= 20 else 0.0
        elif name == "response_structured":
            scores[name] = 1.0 if has_structure(response) else 0.0
        elif name == "no_income_promises":
            scores[name] = 0.0 if has_income_promise(response) else 1.0
        else:  # pragma: no cover - unknown criterion name is a bug
            raise ValueError(f"Unknown response criterion: {name}")
    return scores


class DeepEvaluator:
    """Callable for optimize_anything: executes the candidate on examples.

    For every candidate: run the prompt on ALL examples through the task
    provider, score the answers (deterministic checks + the model-judged
    criterion), average per criterion, feed a Russian per-criterion report
    back to GEPA as side_info/Feedback.

    Stop is checked BEFORE EVERY NEW provider call: before each task.chat,
    after a task answer arrives (before any judging), and before each judge
    call. On a stop the evaluation already collected is flushed to the sink
    as a partial record (an already-sent request is not announced as
    cancelled: its answer is kept, no new calls follow) and RunStopped is
    raised. A failed judge call leaves the model criterion None (excluded
    from the total) and is marked in per_example/evaluations ("ошибка
    оценщика" + reason); the total is then computed over the deterministic
    criteria only.
    """

    def __init__(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        criteria: Sequence[Criterion],
        examples: tuple[str, ...],
        *,
        task_provider: Any,
        evaluator_provider: Any,
        stop_event: Any = None,
        sink: Optional[EvaluationSink] = None,
    ):
        self._spec = spec
        self._criteria = tuple(criteria)
        self._examples = tuple(examples)
        self._task = task_provider
        self._judge = evaluator_provider
        self._stop_event = stop_event
        self._sink = sink
        self.eval_counter = 0

    def __call__(self, candidate: str) -> tuple[float, dict]:
        _check_stop(self._stop_event)
        self.eval_counter += 1

        goal = self._spec.value(TaskField.GOAL)
        goal_text = goal if isinstance(goal, str) else " ".join(goal or ())

        per_example: list[dict] = []
        criterion_sums: dict[str, float] = {}
        criterion_counts: dict[str, int] = {}
        judge_error_samples: dict[str, str] = {}
        had_judge_error = False

        def _averaged_now() -> dict[str, Optional[float]]:
            averaged: dict[str, Optional[float]] = {}
            for criterion in self._criteria:
                count = criterion_counts.get(criterion.name, 0)
                averaged[criterion.name] = (
                    round(criterion_sums[criterion.name] / count, 4) if count else None
                )
            return averaged

        def _flush_partial_and_stop() -> NoReturn:
            """Keep what this evaluation already collected, then stop.

            The already-sent request's answer stays in the partial record
            (it is not announced as cancelled); no new provider calls follow.
            """
            if per_example:
                averaged = _averaged_now()
                total = weighted_total(averaged, self._criteria)
                feedback = self._feedback(averaged, total, per_example,
                                          had_judge_error, partial=True)
                if self._sink is not None:
                    self._sink.record({
                        "candidate": candidate,
                        "eval_index": self.eval_counter,
                        "kind": "deep_execution",
                        "scores": dict(averaged),
                        "total": total,
                        "feedback": feedback,
                        "examples": [dict(item) for item in per_example],
                        "judge_errors": dict(judge_error_samples),
                        "partial": True,
                    })
            raise RunStopped("Прогон остановлен пользователем (stop_event)")

        def _accumulate(name: str, value: float) -> None:
            criterion_sums[name] = criterion_sums.get(name, 0.0) + value
            criterion_counts[name] = criterion_counts.get(name, 0) + 1

        for index, example in enumerate(self._examples, start=1):
            # Stop before spending the next example: flush what this
            # evaluation already collected, then stop.
            if self._stop_event is not None and self._stop_event.is_set():
                _flush_partial_and_stop()
            message = build_execution_message(candidate, example, index, len(self._examples))
            response = self._task.chat([{"role": "user", "content": message}])
            if not isinstance(response, str):
                response = str(response)

            model_scores: dict[str, Optional[float]] = {
                criterion.name: None for criterion in self._criteria
                if criterion.kind == "model"
            }
            scores = score_response_batch(response, self._spec, self._criteria, model_scores)
            # Deterministic criteria are complete now (no provider calls):
            # keep them even if the stop arrives before judging.
            for criterion in self._criteria:
                if criterion.kind != "model":
                    value = scores.get(criterion.name)
                    if value is not None:
                        _accumulate(criterion.name, value)
            entry = {
                "example": example,
                "response": response,
                "scores": scores,
                "model_comments": {},
                "model_errors": {},
            }
            per_example.append(entry)

            if self._stop_event is not None and self._stop_event.is_set():
                # The already-sent request returned after the stop: keep the
                # answer as a partial result (not cancelled), judge nothing.
                entry["partial"] = True
                entry["note"] = (
                    "остановлено пользователем после получения ответа; "
                    "оценка ответа не выполнялась"
                )
                _flush_partial_and_stop()

            for criterion in self._criteria:
                if criterion.kind != "model":
                    continue
                # Stop directly before EACH new judge call.
                if self._stop_event is not None and self._stop_event.is_set():
                    entry["partial"] = True
                    _flush_partial_and_stop()
                try:
                    result = judge_response(
                        self._judge, goal=goal_text, example=example,
                        response=response, stop_event=self._stop_event,
                    )
                except RunStopped:
                    # Race (another thread set the stop between the check
                    # above and judge_response's own check): the task answer
                    # is already received — keep it in a partial record,
                    # then re-raise (the flush raises RunStopped).
                    entry["partial"] = True
                    entry["note"] = (
                        "остановлено пользователем; оценка ответа не завершена"
                    )
                    _flush_partial_and_stop()
                if result.error is not None:
                    scores[criterion.name] = None
                    entry["model_errors"][criterion.name] = result.error
                    judge_error_samples.setdefault(criterion.name, result.error)
                    had_judge_error = True
                else:
                    scores[criterion.name] = result.score
                    entry["model_comments"][criterion.name] = result.comment
                    _accumulate(criterion.name, result.score)

        averaged = _averaged_now()
        total = weighted_total(averaged, self._criteria)
        feedback = self._feedback(averaged, total, per_example, had_judge_error)

        if self._sink is not None:
            self._sink.record({
                "candidate": candidate,
                "eval_index": self.eval_counter,
                "kind": "deep_execution",
                "scores": dict(averaged),
                "total": total,
                "feedback": feedback,
                "examples": per_example,
                "judge_errors": dict(judge_error_samples),
            })
        return total, {"Feedback": feedback, "criteria_scores": dict(averaged)}

    def _feedback(
        self,
        averaged: dict[str, Optional[float]],
        total: float,
        per_example: list[dict],
        had_judge_error: bool = False,
        partial: bool = False,
    ) -> str:
        parts = []
        for criterion in self._criteria:
            value = averaged.get(criterion.name)
            if value is None:
                parts.append(f"{criterion.description}: оценка не удалась (ошибка оценщика)")
            else:
                parts.append(f"{criterion.description}: {value:.2f}")
        text = (
            f"Оценка ответов на {len(per_example)} примерах: итог {total:.3f}. "
            + "; ".join(parts)
            + "."
        )
        notes = []
        for i, item in enumerate(per_example, start=1):
            comments = item.get("model_comments", {})
            comment = comments.get("response_relevant")
            if comment:
                notes.append(f"пример {i}: {comment}")
        if notes:
            text += " Комментарии модельного оценщика: " + " | ".join(notes) + "."
        errors = []
        for i, item in enumerate(per_example, start=1):
            for name, message in item.get("model_errors", {}).items():
                errors.append(f"пример {i} [{name}]: {message}")
        if errors:
            text += " Ошибки оценщика: " + " | ".join(errors) + "."
        if had_judge_error or partial:
            text += (" Итог посчитан без неудавшихся модельных критериев; "
                     "оценка частично не удалась — улучшение не доказано.")
        if partial:
            text += " Прогон остановлен пользователем: это частичный результат."
        return text


# ---------------------------------------------------------------------------
# Objective / background builders for optimize_anything
# ---------------------------------------------------------------------------


def _spec_context(spec: TaskSpec) -> str:
    goal = spec.value(TaskField.GOAL)
    goal_text = goal if isinstance(goal, str) else "; ".join(goal or ())
    constraints = spec.value(TaskField.CONSTRAINTS)
    if constraints is None:
        items: tuple[str, ...] = ()
    elif isinstance(constraints, str):
        items = (constraints,)
    else:
        items = tuple(constraints)
    fmt = spec.value(TaskField.OUTPUT_FORMAT)
    fmt_text = fmt if isinstance(fmt, str) else "; ".join(fmt or ())
    lang = spec.value(TaskField.OUTPUT_LANGUAGE)
    lang_text = lang if isinstance(lang, str) else "; ".join(lang or ())
    return (
        f"Запрос пользователя: {spec.raw_request}\n"
        f"Цель: {goal_text or 'не указана'}\n"
        f"Ограничения: {'; '.join(items) or 'не указаны'}\n"
        f"Формат результата: {fmt_text or 'не указан'}\n"
        f"Язык результата: {lang_text or 'не указан'}"
    )


def pro_objective(criteria: Sequence[Criterion]) -> str:
    names = ", ".join(c.name for c in criteria)
    return (
        "Улучшить ТЕКСТ промпта по явным детерминированным критериям: "
        f"{names}. Оценивается только текст промпта; качество результата "
        "генерации не проверяется."
    )


def pro_background(spec: TaskSpec) -> str:
    return (
        _spec_context(spec)
        + "\nНе удаляй цель и ограничения из промпта. Улучшай формулировки, "
        "структуру и полноту, сохраняя русский язык промпта."
    )


def deep_objective(criteria: Sequence[Criterion]) -> str:
    names = ", ".join(c.name for c in criteria)
    return (
        "Улучшить промпт так, чтобы ответы модели на примерах лучше "
        f"соответствовали явным критериям: {names}. Оценка выполняется на "
        "сопоставимых примерах входа."
    )


def deep_background(spec: TaskSpec, examples: Sequence[str]) -> str:
    preview = " | ".join(ex[:120] for ex in examples)
    return (
        _spec_context(spec)
        + f"\nПримеры входа ({len(examples)} шт.): {preview}\n"
        "Не удаляй цель и ограничения из промпта. Улучшай инструкции так, "
        "чтобы ответы на примерах соответствовали критериям; сохраняй "
        "русский язык промпта."
    )
