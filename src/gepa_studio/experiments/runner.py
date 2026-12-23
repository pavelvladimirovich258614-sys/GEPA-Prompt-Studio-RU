"""ExperimentRunner: QUICK / PRO / DEEP modes on real GEPA 0.1.4.

Honesty rules (contract A):

- QUICK returns the seed draft only: no GEPA, no evaluation, no improvement
  claims; zero provider calls by default.
- PRO runs REAL gepa.optimize_anything with a DETERMINISTIC prompt-TEXT
  evaluator; the claim may only mention the text-score change, never an
  improvement of the generated result.
- DEEP executes the seed and optimized prompts on the SAME comparable
  examples through the task provider, evaluates the answers (deterministic
  checks + one model-judged criterion), feeds the feedback to GEPA, and
  reports the comparison honestly — the result may NOT improve.
- Image/video/audio categories are UNSUPPORTED: Russian explanation and
  ZERO provider calls.
- stop_event is checked inside the evaluator on every call; RunStopped
  escapes optimize_anything (raise_on_exception=True) and the runner maps
  it to STOPPED_BY_USER. BudgetExceededError from a provider inside the
  evaluator maps to STOPPED_BY_BUDGET. Reflection-LM budget exhaustion is
  swallowed by GEPA, so it is detected by a wrapping proxy and reported
  honestly after the fact.

All model calls go ONLY through the injected providers and their budgets;
the runner never constructs providers and never calls the network itself.
"""

from __future__ import annotations

import shutil
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from ..errors import ProviderError
from ..gepa_bridge import as_reflection_lm
from ..strategies import StrategyLevel, get_strategy
from ..task.classify import TaskClassification
from ..task.spec import TaskField, TaskSpec
from ..types import BudgetConfig, BudgetExceededError
from .criteria import build_deep_criteria, build_text_criteria, weighted_total
from .evaluators import (
    DeepEvaluator,
    RunStopped,
    TextEvaluator,
    deep_background,
    deep_objective,
    make_budget_watch,
    pro_background,
    pro_objective,
)

__all__ = [
    "CandidateRecord",
    "ExperimentRunner",
    "MissingProviderRoleError",
    "RunResult",
    "RunStatus",
    "DEMO_NOTE",
]

#: Exact demo-mode disclaimer required by the contract (appended to claim_note).
DEMO_NOTE = ("ДЕМОНСТРАЦИОННЫЙ РЕЖИМ: подменённые модели; результат не "
             "подтверждает качество реальных моделей.")

#: Artifact kinds that imply image/video/audio generation or processing.
MEDIA_ARTIFACT_KINDS = frozenset({"image_prompt", "video_prompt", "audio_prompt"})

#: Categories of the catalog that require media generation/processing.
MEDIA_CATEGORY_IDS = frozenset({
    "photo_generation", "photo_editing", "reverse_from_photo",
    "video_generation", "photo_animation", "reverse_from_video",
    "music", "voice_sfx",
})

#: Canonical fallback examples for DEEP when the spec has no source data.
CANONICAL_EXAMPLES: tuple[str, ...] = (
    "Минимальный ввод: только суть запроса, без дополнительных деталей.",
    "Ввод с уточнением: суть запроса плюс одна важная деталь от пользователя.",
    "Ввод с ограничением: суть запроса плюс требование к объёму и оформлению ответа.",
)


class RunStatus:
    """Run outcomes (string values, user-visible in the app)."""

    RUNNING = "running"
    COMPLETED = "completed"
    STOPPED_BY_USER = "stopped_by_user"
    STOPPED_BY_BUDGET = "stopped_by_budget"
    ERROR = "error"
    UNSUPPORTED = "unsupported"


class MissingProviderRoleError(RuntimeError):
    """A required provider role was not passed to the runner (Russian msg)."""


@dataclass(frozen=True)
class CandidateRecord:
    """One candidate of the run (seed, GEPA proposal or executed variant)."""

    iteration: int
    text: str
    score: float
    source: str   # "seed" | "gepa" | "executed"


@dataclass
class RunResult:
    """Full, transparent result of one experiment run."""

    run_id: str
    mode: str                 # QUICK | PRO | DEEP
    status: str               # RunStatus
    seed_prompt_text: str
    best_prompt_text: Optional[str]
    candidates: list[CandidateRecord] = field(default_factory=list)
    evaluations: list[dict] = field(default_factory=list)   # per-evaluation transparency
    comparison: Optional[dict] = None                        # DEEP: seed vs optimized
    claim_note: str = ""      # Russian, honest statement about the result
    demo: bool = False
    error: Optional[str] = None
    calls_used: int = 0
    cost_summary: dict = field(default_factory=dict)
    criteria: list[dict] = field(default_factory=list)      # used criteria (transparency)
    # GEPA's own metric-call accounting (completed PRO/DEEP runs; None when
    # the run ended early). GEPA 0.1.4 checks max_metric_calls BETWEEN
    # iterations, so the actual count may slightly exceed the budget —
    # reported as-is, honestly.
    metric_calls_used: Optional[int] = None


class _EvaluationSink:
    """Collects every evaluation; keeps a per-candidate-text registry."""

    def __init__(self):
        self.evaluations: list[dict] = []
        self._order: dict[str, int] = {}
        self._totals: dict[str, list[float]] = {}

    def record(self, record: dict) -> None:
        text = record.get("candidate", "")
        if text not in self._order:
            self._order[text] = len(self._order)
        self._totals.setdefault(text, []).append(float(record.get("total", 0.0)))
        self.evaluations.append(record)

    @property
    def ordered_texts(self) -> list[str]:
        return [text for text, _ in sorted(self._order.items(), key=lambda kv: kv[1])]

    def evaluations_of(self, text: str) -> list[dict]:
        return [e for e in self.evaluations if e.get("candidate") == text]

    def mean_score(self, text: str) -> Optional[float]:
        totals = self._totals.get(text)
        if not totals:
            return None
        return round(sum(totals) / len(totals), 4)


def _unwrap_candidate(candidate: Any) -> str:
    """GEPA candidates arrive as str (str-candidate mode); be defensive."""
    if isinstance(candidate, str):
        return candidate
    if isinstance(candidate, dict):
        if len(candidate) == 1:
            return str(next(iter(candidate.values())))
        return str(candidate)
    return str(candidate)


def _is_unsupported_category(classification: Optional[TaskClassification]) -> bool:
    """Image/video/audio generation and processing categories are refused."""
    if classification is None:
        return False
    if any(kind in MEDIA_ARTIFACT_KINDS for kind in classification.artifacts):
        return True
    return classification.primary in MEDIA_CATEGORY_IDS


class ExperimentRunner:
    """Runs QUICK/PRO/DEEP experiments for a prepared task.

    providers: role dict ("task", "reflection", "evaluator") of
    provider-like objects (.chat). Budgets are enforced by those providers;
    `budget` is the run-level declaration recorded for transparency in
    cost_summary. The runner never creates providers or network calls.
    """

    def __init__(
        self,
        *,
        providers: dict[str, Any],
        budget: BudgetConfig,
        demo: bool = False,
        stop_event: Optional[threading.Event] = None,
        run_dir: Optional[Path] = None,
    ):
        self._providers = dict(providers or {})
        self._budget = budget
        self._demo = bool(demo)
        self._stop_event = stop_event
        self._run_dir = Path(run_dir) if run_dir is not None else None

    # -- public API ---------------------------------------------------------

    def run(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        seed_prompt_text: str,
        mode: str,
        *,
        max_metric_calls: Optional[int] = None,
    ) -> RunResult:
        """Run one experiment. Raises ValueError on bad mode/seed input and
        MissingProviderRoleError when a required provider role is missing."""
        if not isinstance(seed_prompt_text, str) or not seed_prompt_text.strip():
            raise ValueError("seed_prompt_text must be a non-empty string")
        if not isinstance(mode, str):
            raise ValueError("Режим должен быть строкой: QUICK, PRO или DEEP.")
        mode_normalized = mode.strip().upper()
        if mode_normalized not in ("QUICK", "PRO", "DEEP"):
            raise ValueError(
                f"Неподдерживаемый режим: {mode!r}. Доступны: QUICK, PRO, DEEP."
            )
        run_id = uuid.uuid4().hex[:12]

        # Stop pre-check for ALL modes (review finding #7): a stop requested
        # before/at start must yield stopped_by_user even in QUICK, where no
        # evaluator would ever see the event. Zero provider calls either way.
        if self._stop_event is not None and self._stop_event.is_set():
            return self._stopped_result(
                run_id=run_id,
                mode=mode_normalized,
                stop_kind="stopped_by_user",
                error_message=None,
                seed_prompt_text=seed_prompt_text,
                candidates=[],
                evaluations=[],
                criteria=[],
            )

        seed_record = CandidateRecord(iteration=0, text=seed_prompt_text, score=0.0, source="seed")

        # Media categories: honest refusal BEFORE any provider call.
        if _is_unsupported_category(classification):
            return RunResult(
                run_id=run_id,
                mode=mode_normalized,
                status=RunStatus.UNSUPPORTED,
                seed_prompt_text=seed_prompt_text,
                best_prompt_text=None,
                candidates=[seed_record],
                evaluations=[],
                comparison=None,
                claim_note=(
                    "UNSUPPORTED: категория задачи относится к генерации/обработке "
                    "изображений, видео или аудио. Студия не выполняет такие прогоны: "
                    "мультимодальные модели не подключены, а генерация медиа требует "
                    "отдельного подтверждения бюджета владельцем. "
                    "Вызовы провайдеров не выполнялись (0)."
                ),
                demo=self._demo,
                error=None,
                calls_used=0,
                cost_summary=self._cost_summary(),
                criteria=[],
            )

        if mode_normalized == "QUICK":
            return self._run_quick(run_id, mode_normalized, seed_prompt_text, seed_record)
        if mode_normalized == "PRO":
            return self._run_pro(
                spec, classification, run_id, mode_normalized, seed_prompt_text,
                max_metric_calls,
            )
        return self._run_deep(
            spec, classification, run_id, mode_normalized, seed_prompt_text,
            max_metric_calls,
        )

    # -- QUICK ----------------------------------------------------------------

    def _run_quick(
        self,
        run_id: str,
        mode: str,
        seed_prompt_text: str,
        seed_record: CandidateRecord,
    ) -> RunResult:
        note = (
            "QUICK: возвращён исходный (seed) промпт без оптимизации и без оценки. "
            "Это черновик: улучшение не доказано."
        )
        return RunResult(
            run_id=run_id,
            mode=mode,
            status=RunStatus.COMPLETED,
            seed_prompt_text=seed_prompt_text,
            best_prompt_text=seed_prompt_text,
            candidates=[seed_record],
            evaluations=[],
            comparison=None,
            claim_note=self._with_demo(note),
            demo=self._demo,
            error=None,
            calls_used=0,
            cost_summary=self._cost_summary(),
            criteria=[],
        )

    # -- PRO -------------------------------------------------------------------

    def _run_pro(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        run_id: str,
        mode: str,
        seed_prompt_text: str,
        max_metric_calls: Optional[int],
    ) -> RunResult:
        missing = self._missing_roles(("reflection",))
        if missing:
            raise MissingProviderRoleError(
                "Для режима PRO не хватает ролей провайдеров: "
                + ", ".join(missing)
                + ". Передайте провайдера для роли reflection (его бюджет применяется)."
            )

        criteria = build_text_criteria(spec)
        sink = _EvaluationSink()
        reflection = make_budget_watch(self._providers["reflection"])
        evaluator = TextEvaluator(
            spec, criteria, stop_event=self._stop_event, sink=sink
        )
        budget_calls = self._default_metric_calls(StrategyLevel.PRO, max_metric_calls)

        gepa_result, stop_kind, error_message = self._run_optimize(
            run_id=run_id,
            seed_prompt_text=seed_prompt_text,
            evaluator=evaluator,
            reflection=reflection,
            objective=pro_objective(criteria),
            background=pro_background(spec),
            max_metric_calls=budget_calls,
        )

        candidates = self._collect_candidates(sink, seed_prompt_text)
        seed_score = sink.mean_score(seed_prompt_text) or 0.0

        if stop_kind is not None:
            return self._stopped_result(
                run_id=run_id, mode=mode, stop_kind=stop_kind,
                error_message=error_message, seed_prompt_text=seed_prompt_text,
                candidates=candidates, evaluations=sink.evaluations,
                criteria=criteria,
            )

        best_text = _unwrap_candidate(gepa_result.best_candidate)
        best_score = sink.mean_score(best_text) or 0.0
        budget_limited = getattr(reflection, "budget_hit", None) is not None

        claim = self._pro_claim(seed_score, best_score, best_text, seed_prompt_text,
                                len(candidates), budget_limited)
        status = RunStatus.STOPPED_BY_BUDGET if budget_limited else RunStatus.COMPLETED
        return RunResult(
            run_id=run_id,
            mode=mode,
            status=status,
            seed_prompt_text=seed_prompt_text,
            best_prompt_text=best_text,
            candidates=candidates,
            evaluations=list(sink.evaluations),
            comparison=None,
            claim_note=self._with_demo(claim),
            demo=self._demo,
            error=None,
            calls_used=self._calls_used(),
            cost_summary=self._cost_summary(),
            criteria=[c.to_dict() for c in criteria],
            metric_calls_used=getattr(gepa_result, "total_metric_calls", None),
        )

    def _pro_claim(self, seed_score: float, best_score: float, best_text: str,
                   seed_text: str, n_candidates: int, budget_limited: bool) -> str:
        if budget_limited:
            note = (
                "Прогон ограничен бюджетом: бюджет провайдера рефлексии исчерпан в ходе "
                "прогона; GEPA продолжал цикл без новых кандидатов. "
            )
        else:
            note = ""
        if best_text == seed_text or best_score <= seed_score:
            note += (
                f"PRO: оптимизация не улучшила оценку ТЕКСТА промпта по детерминированным "
                f"критериям (итог {seed_score:.3f}). "
            )
        else:
            note += (
                f"PRO: изменилась оценка ТЕКСТА промпта по детерминированным критериям: "
                f"{seed_score:.3f} → {best_score:.3f}. "
                "Улучшение РЕЗУЛЬТАТА генерации не проверялось (для этого нужен режим DEEP). "
            )
        if n_candidates <= 1:
            note += "GEPA не предложил принятых кандидатов."
        return note

    # -- DEEP --------------------------------------------------------------------

    def _run_deep(
        self,
        spec: TaskSpec,
        classification: Optional[TaskClassification],
        run_id: str,
        mode: str,
        seed_prompt_text: str,
        max_metric_calls: Optional[int],
    ) -> RunResult:
        missing = self._missing_roles(("task", "evaluator", "reflection"))
        if missing:
            raise MissingProviderRoleError(
                "Для режима DEEP не хватает ролей провайдеров: "
                + ", ".join(missing)
                + ". DEEP выполняет промпты через роль task, оценивает ответы через роль "
                "evaluator и оптимизирует через роль reflection."
            )

        criteria = build_deep_criteria(spec)
        examples = self._deep_examples(spec)
        sink = _EvaluationSink()
        reflection = make_budget_watch(self._providers["reflection"])
        evaluator = DeepEvaluator(
            spec, classification, criteria, examples,
            task_provider=self._providers["task"],
            evaluator_provider=self._providers["evaluator"],
            stop_event=self._stop_event,
            sink=sink,
        )
        budget_calls = self._default_metric_calls(StrategyLevel.DEEP, max_metric_calls)

        gepa_result, stop_kind, error_message = self._run_optimize(
            run_id=run_id,
            seed_prompt_text=seed_prompt_text,
            evaluator=evaluator,
            reflection=reflection,
            objective=deep_objective(criteria),
            background=deep_background(spec, examples),
            max_metric_calls=budget_calls,
        )

        candidates = self._collect_candidates(sink, seed_prompt_text)

        if stop_kind is not None:
            return self._stopped_result(
                run_id=run_id, mode=mode, stop_kind=stop_kind,
                error_message=error_message, seed_prompt_text=seed_prompt_text,
                candidates=candidates, evaluations=sink.evaluations,
                criteria=criteria,
            )

        best_text = _unwrap_candidate(gepa_result.best_candidate)
        comparison = self._deep_comparison(sink, seed_prompt_text, best_text, criteria, examples)
        budget_limited = getattr(reflection, "budget_hit", None) is not None

        claim = self._deep_claim(comparison, len(examples), budget_limited)
        status = RunStatus.STOPPED_BY_BUDGET if budget_limited else RunStatus.COMPLETED
        return RunResult(
            run_id=run_id,
            mode=mode,
            status=status,
            seed_prompt_text=seed_prompt_text,
            best_prompt_text=best_text,
            candidates=candidates,
            evaluations=list(sink.evaluations),
            comparison=comparison,
            claim_note=self._with_demo(claim),
            demo=self._demo,
            error=None,
            calls_used=self._calls_used(),
            cost_summary=self._cost_summary(),
            criteria=[c.to_dict() for c in criteria],
            metric_calls_used=getattr(gepa_result, "total_metric_calls", None),
        )

    def _deep_claim(self, comparison: Optional[dict], n_examples: int,
                    budget_limited: bool) -> str:
        note = ""
        if budget_limited:
            note += (
                "Прогон ограничен бюджетом: бюджет провайдера рефлексии исчерпан в ходе "
                "прогона; GEPA продолжал цикл без новых кандидатов. "
            )
        if comparison is None:
            return note + ("DEEP: сравнение недоступно: недостаточно выполненных "
                           "оценок для честного вывода.")
        seed_total = comparison["seed"]["total"]
        best_total = comparison["optimized"]["total"]
        if comparison.get("partial_evaluation"):
            # A judge error never confirms an improvement: say so explicitly.
            note += (
                f"DEEP: промпты выполнены на {n_examples} примерах; оценка частично "
                f"не удалась — улучшение не доказано (ошибка оценщика: часть модельных "
                f"оценок не выполнена, итоги посчитаны без них). Средние оценки: "
                f"seed {seed_total:.3f} → оптимизированный {best_total:.3f} — "
                "числа несопоставимы, утверждать улучшение результата нельзя."
            )
            return note
        if comparison["improved"]:
            note += (
                f"DEEP: промпты выполнены на {n_examples} примерах; средняя оценка ответов: "
                f"seed {seed_total:.3f} → оптимизированный {best_total:.3f}. "
                "Результат улучшен (оценка ответов на сопоставимых примерах)."
            )
        elif comparison["outcome"] == "worse":
            note += (
                f"DEEP: промпты выполнены на {n_examples} примерах; средняя оценка ответов: "
                f"seed {seed_total:.3f} → оптимизированный {best_total:.3f}. "
                "Улучшения нет: оценка оптимизированного промпта ниже — честно фиксируем."
            )
        else:
            note += (
                f"DEEP: промпты выполнены на {n_examples} примерах; средняя оценка ответов: "
                f"seed {seed_total:.3f} → оптимизированный {best_total:.3f}. "
                "Улучшение не зафиксировано (оценка не изменилась)."
            )
        return note

    def _deep_comparison(
        self,
        sink: _EvaluationSink,
        seed_text: str,
        best_text: str,
        criteria,
        examples: tuple[str, ...],
    ) -> Optional[dict]:
        """Averaged per-criterion comparison of seed vs optimized executions.

        A judge error (score=None, marked "judge_errors" in the evaluation)
        must never confirm an improvement: the comparison is marked
        "partial_evaluation" and `improved` is forced to False (the totals
        may then be computed over different criteria sets and are not a
        proof of anything).
        """
        seed_evals = sink.evaluations_of(seed_text)
        best_evals = sink.evaluations_of(best_text)
        if not seed_evals or not best_evals:
            return None

        partial_evaluation = any(
            evaluation.get("judge_errors")
            for evaluation in (*seed_evals, *best_evals)
        )

        def averaged(eval_list: list[dict]) -> tuple[dict[str, Optional[float]], float]:
            means: dict[str, Optional[float]] = {}
            for criterion in criteria:
                values = []
                for evaluation in eval_list:
                    value = evaluation.get("scores", {}).get(criterion.name)
                    if isinstance(value, bool) or not isinstance(value, (int, float)):
                        continue  # None (judge error) or garbage: no value
                    values.append(float(value))
                means[criterion.name] = (
                    round(sum(values) / len(values), 4) if values else None
                )
            return means, weighted_total(means, criteria)

        seed_means, seed_total = averaged(seed_evals)
        best_means, best_total = averaged(best_evals)
        eps = 1e-9
        if best_total > seed_total + eps:
            outcome = "improved"
        elif best_total < seed_total - eps:
            outcome = "worse"
        else:
            outcome = "equal"
        note = ("Сравнение средних оценок ответов seed и оптимизированного промптов "
                "на одних и тех же примерах входа.")
        if partial_evaluation:
            note += (" Оценка частично не удалась (ошибка оценщика): часть модельных "
                     "оценок не выполнена, итоги посчитаны без них — улучшение "
                     "не доказано.")
        return {
            "examples": list(examples),
            "seed": {
                "criteria": seed_means,
                "total": seed_total,
                "executions": len(seed_evals),
            },
            "optimized": {
                "criteria": best_means,
                "total": best_total,
                "executions": len(best_evals),
            },
            "improved": outcome == "improved" and not partial_evaluation,
            "outcome": outcome,
            "partial_evaluation": partial_evaluation,
            "note": note,
        }

    # -- GEPA invocation ------------------------------------------------------

    def _run_optimize(
        self,
        *,
        run_id: str,
        seed_prompt_text: str,
        evaluator: Any,
        reflection: Any,
        objective: str,
        background: str,
        max_metric_calls: int,
    ) -> tuple[Optional[Any], Optional[str], Optional[str]]:
        """Call optimize_anything once; classify how the run ended.

        Returns (gepa_result, stop_kind, error_message): stop_kind is None
        for a normal completion, else "stopped_by_user"/"stopped_by_budget"/
        "error". RunStopped must escape optimize_anything — this relies on
        EngineConfig.raise_on_exception=True (verified for GEPA 0.1.4).
        """
        from gepa.optimize_anything import (
            EngineConfig,
            GEPAConfig,
            ReflectionConfig,
            optimize_anything,
        )

        tmp_dir: Optional[str] = None
        if self._run_dir is not None:
            # Per-run subdirectory: never resume state from a foreign run.
            run_dir = self._run_dir / f"run_{run_id}"
            run_dir.mkdir(parents=True, exist_ok=True)
        else:
            tmp_dir = tempfile.mkdtemp(prefix="gepa_studio_run_")
            run_dir = Path(tmp_dir)
        try:
            result = optimize_anything(
                seed_candidate=seed_prompt_text,
                evaluator=evaluator,
                objective=objective,
                background=background,
                config=GEPAConfig(
                    engine=EngineConfig(
                        max_metric_calls=max_metric_calls,
                        run_dir=str(run_dir),
                        raise_on_exception=True,
                        parallel=False,
                        track_best_outputs=True,
                        display_progress_bar=False,
                        # Standard pickle is enough (candidates are plain
                        # strings); cloudpickle is not a project dependency.
                        use_cloudpickle=False,
                        seed=0,
                    ),
                    reflection=ReflectionConfig(reflection_lm=as_reflection_lm(reflection)),
                ),
            )
            return result, None, None
        except RunStopped as exc:
            return None, "stopped_by_user", str(exc)
        except BudgetExceededError as exc:  # UnknownCostError is a subclass
            return None, "stopped_by_budget", str(exc)
        except ProviderError as exc:
            return None, "error", f"Ошибка провайдера во время прогона: {exc}"
        except Exception as exc:  # noqa: BLE001 - surfaced as an honest ERROR run
            return None, "error", f"Ошибка во время прогона: {exc}"
        finally:
            if tmp_dir is not None:
                shutil.rmtree(tmp_dir, ignore_errors=True)

    def _stopped_result(
        self,
        *,
        run_id: str,
        mode: str,
        stop_kind: str,
        error_message: Optional[str],
        seed_prompt_text: str,
        candidates: list[CandidateRecord],
        evaluations: list[dict],
        criteria,
    ) -> RunResult:
        calls = self._calls_used()
        if stop_kind == "stopped_by_user":
            status = RunStatus.STOPPED_BY_USER
            note = (
                f"Прогон остановлен пользователем. Выполнено вызовов провайдера (sent): "
                f"{calls}. Уже отправленные запросы не прерывались и не объявляются "
                "отменёнными — их ответы учтены в частичных результатах; новые вызовы "
                "после остановки не выполнялись. Частичные результаты сохранены; "
                "оптимизация не завершена."
            )
            error = None
        elif stop_kind == "stopped_by_budget":
            status = RunStatus.STOPPED_BY_BUDGET
            note = (
                f"Прогон остановлен по бюджету провайдера ({error_message}). "
                f"Всего отправленных вызовов по всем ролям: {calls}; по провайдеру "
                "с исчерпанным лимитом вызовов не больше его лимита. "
                "Оптимизация не завершена."
            )
            error = None
        else:
            status = RunStatus.ERROR
            note = f"Прогон завершился ошибкой: {error_message}"
            error = error_message
        return RunResult(
            run_id=run_id,
            mode=mode,
            status=status,
            seed_prompt_text=seed_prompt_text,
            best_prompt_text=None,
            candidates=candidates,
            evaluations=evaluations,
            comparison=None,
            claim_note=self._with_demo(note),
            demo=self._demo,
            error=error,
            calls_used=calls,
            cost_summary=self._cost_summary(),
            criteria=[c.to_dict() for c in criteria],
        )

    # -- shared helpers ---------------------------------------------------------

    def _with_demo(self, note: str) -> str:
        if self._demo:
            return note.rstrip() + " " + DEMO_NOTE
        return note

    def _missing_roles(self, required: tuple[str, ...]) -> tuple[str, ...]:
        missing = []
        for role in required:
            provider = self._providers.get(role)
            if provider is None or not callable(getattr(provider, "chat", None)):
                missing.append(role)
        return tuple(missing)

    @staticmethod
    def _default_metric_calls(level: StrategyLevel, max_metric_calls: Optional[int]) -> int:
        if max_metric_calls is not None and max_metric_calls > 0:
            return max_metric_calls
        return get_strategy(level).default_max_metric_calls or 10

    @staticmethod
    def _deep_examples(spec: TaskSpec) -> tuple[str, ...]:
        """2-4 comparable examples: source data first, canonical stubs to pad."""
        value = spec.value(TaskField.SOURCE_DATA)
        if value is None:
            items: tuple[str, ...] = ()
        elif isinstance(value, str):
            items = (value,)
        else:
            items = tuple(value)
        examples = list(items[:4])
        if len(examples) < 2:
            examples.extend(CANONICAL_EXAMPLES[: 2 - len(examples)])
        return tuple(examples[:4])

    def _collect_candidates(
        self, sink: _EvaluationSink, seed_text: str
    ) -> list[CandidateRecord]:
        records: list[CandidateRecord] = []
        for text in sink.ordered_texts:
            score = sink.mean_score(text) or 0.0
            source = "seed" if text == seed_text else "gepa"
            records.append(
                CandidateRecord(
                    iteration=len(records), text=text, score=score, source=source
                )
            )
        return records

    def _trackers(self) -> list[Any]:
        trackers: dict[int, Any] = {}
        for provider in self._providers.values():
            tracker = getattr(provider, "tracker", None)
            if tracker is not None and id(tracker) not in trackers:
                trackers[id(tracker)] = tracker
        return list(trackers.values())

    def _calls_used(self) -> int:
        """Actually EXECUTED (sent) logical calls across all role trackers."""
        return sum(int(t.sent_call_count) for t in self._trackers())

    def _cost_summary(self) -> dict:
        """Aggregated, honest cost summary of all role trackers."""
        trackers = self._trackers()
        if not trackers:
            return {
                "calls": 0,
                "sent_calls": 0,
                "http_attempts": 0,
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_cost_usd": None,
                "has_unknown_cost": False,
                "reserved_cost_usd": 0.0,
                "in_flight_calls": 0,
                "budget": self._budget_dict(),
            }
        total_cost: Optional[float] = 0.0
        for tracker in trackers:
            tracker_total = tracker.total_cost_usd
            if tracker_total is None:
                total_cost = None
                break
            total_cost += tracker_total
        return {
            "calls": sum(int(t.call_count) for t in trackers),
            "sent_calls": sum(int(t.sent_call_count) for t in trackers),
            "http_attempts": sum(int(t.total_attempts) for t in trackers),
            "prompt_tokens": sum(int(t.total_prompt_tokens) for t in trackers),
            "completion_tokens": sum(int(t.total_completion_tokens) for t in trackers),
            "total_cost_usd": total_cost,
            "has_unknown_cost": any(bool(t.has_unknown_cost) for t in trackers),
            "reserved_cost_usd": round(
                sum(float(t.reserved_cost_usd) for t in trackers), 6
            ),
            "in_flight_calls": sum(int(t.in_flight_calls) for t in trackers),
            "budget": self._budget_dict(),
        }

    def _budget_dict(self) -> dict:
        return {
            "max_cost_usd": self._budget.max_cost_usd,
            "max_calls": self._budget.max_calls,
            "max_prompt_tokens": self._budget.max_prompt_tokens,
            "max_completion_tokens": self._budget.max_completion_tokens,
            "unknown_cost_policy": self._budget.unknown_cost_policy,
        }
