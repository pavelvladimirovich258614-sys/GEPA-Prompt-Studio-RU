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

- The evaluator checks stop_event on EVERY call and raises RunStopped.
- All model calls go ONLY through the injected providers (their budgets).
- Deterministic checks and model-judged scores are kept apart ("kind").
"""

from __future__ import annotations

import json
import re
from typing import Any, Optional, Protocol, Sequence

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


def judge_response(
    evaluator_provider: Any, *, goal: str, example: str, response: str
) -> tuple[float, str]:
    """One strict-JSON model judgment of a response (0..1 + comment).

    Malformed JSON is scored 0.0 with an explicit note in the comment (the
    same evaluator provider judges every candidate, so failures stay fair);
    provider EXCEPTIONS propagate (budget -> STOPPED_BY_BUDGET, others ->
    run ERROR).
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
    answer = evaluator_provider.chat([{"role": "user", "content": message}])
    if not isinstance(answer, str):
        return 0.0, "модельная оценка не удалась: пустой ответ оценщика"
    stripped = answer.strip()
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", stripped)
        stripped = re.sub(r"\s*```$", "", stripped).strip()
    try:
        data = json.loads(stripped)
    except (json.JSONDecodeError, ValueError):
        return 0.0, "модельная оценка не удалась: ответ оценщика не в формате JSON"
    if not isinstance(data, dict) or "score" not in data:
        return 0.0, "модельная оценка не удалась: в JSON нет поля score"
    try:
        score = float(data["score"])
    except (TypeError, ValueError):
        return 0.0, "модельная оценка не удалась: score не число"
    score = max(0.0, min(1.0, score))
    comment = data.get("comment")
    comment = comment if isinstance(comment, str) and comment.strip() else "без комментария"
    return score, comment


def score_response_batch(
    response: str, spec: TaskSpec, criteria: Sequence[Criterion], model_scores: dict[str, float]
) -> dict[str, float]:
    """Per-criterion scores of ONE response (deterministic + model results)."""
    scores: dict[str, float] = {}
    for criterion in criteria:
        name = criterion.name
        if criterion.kind == "model":
            scores[name] = model_scores.get(name, 0.0)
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
        criterion_sums: dict[str, float] = {c.name: 0.0 for c in self._criteria}
        for index, example in enumerate(self._examples, start=1):
            # Stop is honored not only between evaluator calls but also
            # between examples: a user stop must not spend the remaining
            # examples of the current execution.
            _check_stop(self._stop_event)
            message = build_execution_message(candidate, example, index, len(self._examples))
            response = self._task.chat([{"role": "user", "content": message}])
            if not isinstance(response, str):
                response = str(response)

            model_scores: dict[str, float] = {}
            model_comments: dict[str, str] = {}
            for criterion in self._criteria:
                if criterion.kind != "model":
                    continue
                score, comment = judge_response(
                    self._judge, goal=goal_text, example=example, response=response
                )
                model_scores[criterion.name] = score
                model_comments[criterion.name] = comment

            scores = score_response_batch(response, self._spec, self._criteria, model_scores)
            for name, value in scores.items():
                criterion_sums[name] += value
            per_example.append({
                "example": example,
                "response": response,
                "scores": dict(scores),
                "model_comments": model_comments,
            })

        n = len(self._examples)
        averaged = {name: round(total / n, 4) for name, total in criterion_sums.items()}
        total = weighted_total(averaged, self._criteria)
        feedback = self._feedback(averaged, total, per_example)

        if self._sink is not None:
            self._sink.record({
                "candidate": candidate,
                "eval_index": self.eval_counter,
                "kind": "deep_execution",
                "scores": dict(averaged),
                "total": total,
                "feedback": feedback,
                "examples": per_example,
            })
        return total, {"Feedback": feedback, "criteria_scores": dict(averaged)}

    def _feedback(self, averaged: dict[str, float], total: float, per_example: list[dict]) -> str:
        parts = [
            f"{criterion.description}: {averaged.get(criterion.name, 0.0):.2f}"
            for criterion in self._criteria
        ]
        notes = []
        for i, item in enumerate(per_example, start=1):
            comments = item.get("model_comments", {})
            comment = comments.get("response_relevant")
            if comment:
                notes.append(f"пример {i}: {comment}")
        text = (
            f"Оценка ответов на {len(per_example)} примерах: итог {total:.3f}. "
            + "; ".join(parts)
            + "."
        )
        if notes:
            text += " Комментарии модельного оценщика: " + " | ".join(notes) + "."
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
