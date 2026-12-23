"""Run manager (contract B §4.2): exactly ONE active experiment per app.

- POST /api/runs -> a queued record in HistoryStore + a worker daemon thread;
- the worker flips the status to running, builds the run's CostTracker and
  providers (through an injected factory), then calls the ExperimentRunner;
- ExperimentRunner is imported LAZILY behind the default factory so this
  workstream's tests pass both before and after workstream A lands the
  gepa_studio.experiments package;
- stop() sets a threading.Event consumed inside the runner's evaluator;
- on ANY terminal outcome the run record is updated in HistoryStore with the
  public result and tracker.summary() (cost_json, has_unknown_cost included).
"""

from __future__ import annotations

import logging
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Optional

from gepa_studio.pricing import CostTracker
from gepa_studio.storage import HistoryStore
from gepa_studio.types import BudgetConfig, BudgetExceededError, UnknownCostError

__all__ = [
    "RunManager",
    "ActiveRunExistsError",
    "ExperimentsUnavailableError",
    "RUN_STATUS_QUEUED",
    "RUN_STATUS_RUNNING",
    "TERMINAL_RUN_STATUSES",
]

RUN_STATUS_QUEUED = "queued"
RUN_STATUS_RUNNING = "running"
TERMINAL_RUN_STATUSES = (
    "completed", "stopped_by_user", "stopped_by_budget", "error", "unsupported",
)

#: Statuses produced by the ExperimentRunner (contract A) map 1:1 by string.
_STATUS_ALIASES = {
    "running": "running",  # defensive: a non-terminal result status is an error
    "completed": "completed",
    "stopped_by_user": "stopped_by_user",
    "stopped_by_budget": "stopped_by_budget",
    "error": "error",
    "unsupported": "unsupported",
}


class ActiveRunExistsError(RuntimeError):
    """Raised by start() when another experiment is already active (409)."""

    def __init__(self, active_run_id: str):
        super().__init__(f"active run {active_run_id} exists")
        self.active_run_id = active_run_id


class ExperimentsUnavailableError(RuntimeError):
    """gepa_studio.experiments (workstream A) is not importable yet."""


def default_runner_factory(
    *, providers: dict, budget: BudgetConfig, demo: bool,
    stop_event: threading.Event, run_dir: Path,
):
    """Lazily import and construct the real ExperimentRunner (workstream A)."""
    try:
        from gepa_studio.experiments import ExperimentRunner
    except ImportError as exc:
        raise ExperimentsUnavailableError(
            "Модуль экспериментов (gepa_studio.experiments) ещё не подключён: "
            "запуск экспериментов недоступен до интеграции."
        ) from exc
    return ExperimentRunner(
        providers=providers, budget=budget, demo=demo,
        stop_event=stop_event, run_dir=run_dir,
    )


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class _Job:
    """Everything the worker thread needs; built once, immutable afterwards."""

    run_id: str
    task_id: str
    mode: str
    demo: bool
    seed_prompt_text: str
    spec: Any
    classification: Any
    providers_factory: Callable[[CostTracker], dict]
    budget: BudgetConfig
    max_metric_calls: Optional[int]
    run_dir: Path
    stop_event: threading.Event = field(default_factory=threading.Event)


@dataclass
class ActiveRun:
    run_id: str
    task_id: str
    status: str
    stop_event: threading.Event


def _normalize_cost(cost: dict) -> dict:
    """Canonical cost record stored in history (review findings #5/#6).

    Two source forms exist:
    - ExperimentRunner.cost_summary ("calls" = logical calls, "sent_calls",
      "http_attempts", no "confirmed_cost_usd");
    - CostTracker.summary() ("calls" = record count incl. unsent attempts,
      "logical_calls", "http_attempts_incl_retries", "confirmed_cost_usd").
    Output: "calls" always means LOGICAL calls; every key below exists;
    unknown values stay None instead of being invented as 0.
    """
    out = dict(cost)
    if "logical_calls" in out:  # tracker.summary() form
        out["calls"] = out.get("logical_calls")
        out["http_attempts"] = out.get("http_attempts_incl_retries")
        out["sent_calls"] = None  # not derivable from this form; do not invent
        out.pop("logical_calls", None)
        out.pop("http_attempts_incl_retries", None)
    else:  # runner cost_summary form
        out.setdefault("sent_calls", out.get("calls"))
        out.setdefault("http_attempts", None)
    out.setdefault("calls", None)
    out.setdefault("total_cost_usd", None)
    out.setdefault("confirmed_cost_usd", None)
    out.setdefault("has_unknown_cost", False)
    out.setdefault("reserved_cost_usd", 0.0)
    out.setdefault("in_flight_calls", 0)
    out.setdefault("prompt_tokens", None)
    out.setdefault("completion_tokens", None)
    return out


class RunManager:
    """Owns the single active experiment slot and its worker thread."""

    def __init__(
        self,
        *,
        history: HistoryStore,
        work_dir: Path,
        runner_factory: Optional[Callable[..., Any]] = None,
    ):
        self._history = history
        self._work_dir = Path(work_dir)
        self._runner_factory = runner_factory or default_runner_factory
        self._lock = threading.Lock()
        self._active: Optional[ActiveRun] = None
        self._log = logging.getLogger("gepa_studio.app.runs")

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def start(
        self,
        *,
        task_id: str,
        mode: str,
        demo: bool,
        seed_prompt_text: str,
        spec: Any,
        classification: Any,
        providers_factory: Callable[[CostTracker], dict],
        budget: BudgetConfig,
        max_metric_calls: Optional[int] = None,
        params: Optional[dict] = None,
    ) -> str:
        """Register and launch a run; returns its id.

        Raises ActiveRunExistsError when an experiment is already active.
        """
        with self._lock:
            if self._active is not None:
                raise ActiveRunExistsError(self._active.run_id)
            run_id = uuid.uuid4().hex[:12]
            run_dir = self._work_dir / run_id
            stop_event = threading.Event()
            job = _Job(
                run_id=run_id, task_id=task_id, mode=mode, demo=demo,
                seed_prompt_text=seed_prompt_text, spec=spec,
                classification=classification,
                providers_factory=providers_factory, budget=budget,
                max_metric_calls=max_metric_calls, run_dir=run_dir,
                stop_event=stop_event,
            )
            self._active = ActiveRun(
                run_id=run_id, task_id=task_id,
                status=RUN_STATUS_QUEUED, stop_event=stop_event,
            )
        # Everything AFTER the slot is taken is failure-prone (disk, DB,
        # thread start): any failure here must release the slot again, or a
        # broken save_run/mkdir would leave a phantom "active" run that
        # answers 409 to every later POST until the process restarts
        # (review finding #1).
        try:
            run_dir.mkdir(parents=True, exist_ok=True)
            self._history.save_run({
                "run_id": run_id,
                "task_id": task_id,
                "mode": mode,
                "status": RUN_STATUS_QUEUED,
                "demo": demo,
                "params": params or {},
                "seed_prompt_text": seed_prompt_text,
                "created_at": _utcnow(),
            })
            thread = threading.Thread(
                target=self._worker, args=(job,),
                name=f"studio-run-{run_id}", daemon=True,
            )
            thread.start()
        except Exception:
            with self._lock:
                if self._active is not None and self._active.run_id == run_id:
                    self._active = None
            raise
        return run_id

    def stop(self, run_id: str) -> Optional[bool]:
        """Set the stop event of the active run.

        Returns True when the event was set now or was already set
        (idempotent), False when the run exists but is no longer active,
        None when the run is unknown.
        """
        with self._lock:
            active = self._active
        if active is not None and active.run_id == run_id:
            already = active.stop_event.is_set()
            active.stop_event.set()
            return True if not already else True  # idempotent
        if self._history.get_run(run_id) is None:
            return None
        return False

    def active_run(self) -> Optional[dict]:
        with self._lock:
            active = self._active
        if active is None:
            return None
        return {"run_id": active.run_id, "task_id": active.task_id, "status": active.status}

    # ------------------------------------------------------------------
    # Worker thread
    # ------------------------------------------------------------------

    def _worker(self, job: _Job) -> None:
        tracker = CostTracker(budget=job.budget)
        try:
            self._mark_running(job.run_id)
            providers = job.providers_factory(tracker)
            runner = self._runner_factory(
                providers=providers, budget=job.budget, demo=job.demo,
                stop_event=job.stop_event, run_dir=job.run_dir,
            )
            result = runner.run(
                job.spec, job.classification, job.seed_prompt_text, job.mode,
                max_metric_calls=job.max_metric_calls,
            )
            self._store_result(job, tracker, result)
        except (BudgetExceededError, UnknownCostError):
            self._log.info("run %s stopped by budget", job.run_id)
            self._finish(job, status="stopped_by_budget", error=(
                "Эксперимент остановлен по бюджету: лимит запуска исчерпан "
                "(неизвестная стоимость не считается бесплатной)."
            ), tracker=tracker)
        except ExperimentsUnavailableError as exc:
            self._finish(job, status="error", error=str(exc), tracker=tracker)
        except Exception:
            self._log.exception("run %s failed with an unexpected error", job.run_id)
            self._finish(job, status="error", error=(
                "Внутренняя ошибка эксперимента. Подробности в журнале приложения."
            ), tracker=tracker)
        finally:
            with self._lock:
                if self._active is not None and self._active.run_id == job.run_id:
                    self._active = None

    def _mark_running(self, run_id: str) -> None:
        with self._lock:
            if self._active is not None and self._active.run_id == run_id:
                self._active.status = RUN_STATUS_RUNNING
        self._history.update_run(run_id, status=RUN_STATUS_RUNNING)

    def _store_result(self, job: _Job, tracker: CostTracker, result: Any) -> None:
        raw_status = str(getattr(result, "status", "") or "error")
        status = _STATUS_ALIASES.get(raw_status)
        if status is None or status == "running":
            status = "error"
        cost = getattr(result, "cost_summary", None)
        if not isinstance(cost, dict) or not cost:
            cost = tracker.summary()
        # One canonical cost form in history (review findings #5/#6):
        # "calls" is ALWAYS logical calls, "sent_calls" is sent ones, and
        # "confirmed_cost_usd" exists explicitly (None = not known).
        cost = _normalize_cost(cost)
        candidates = []
        for candidate in getattr(result, "candidates", None) or []:
            candidates.append({
                "iteration": getattr(candidate, "iteration", 0),
                "text": getattr(candidate, "text", ""),
                "score": getattr(candidate, "score", 0.0),
                "source": getattr(candidate, "source", ""),
            })
        seed = getattr(result, "seed_prompt_text", None) or job.seed_prompt_text
        result_payload = {
            "run_id": job.run_id,
            "mode": getattr(result, "mode", job.mode) or job.mode,
            "status": status,
            "seed_prompt_text": seed,
            "best_prompt_text": getattr(result, "best_prompt_text", None),
            "candidates": candidates,
            "evaluations": list(getattr(result, "evaluations", None) or []),
            "criteria": list(getattr(result, "criteria", None) or []),
            "comparison": getattr(result, "comparison", None),
            "claim_note": getattr(result, "claim_note", ""),
            "demo": bool(getattr(result, "demo", job.demo)),
            "error": getattr(result, "error", None),
            "calls_used": getattr(result, "calls_used", tracker.call_count),
            "metric_calls_used": getattr(result, "metric_calls_used", None),
        }
        self._history.update_run(
            job.run_id,
            status=status,
            result=result_payload,
            seed_prompt_text=seed,
            best_prompt_text=result_payload["best_prompt_text"],
            error=result_payload["error"],
            finished_at=_utcnow(),
            cost=cost,
        )

    def _finish(
        self, job: _Job, *, status: str, error: str, tracker: CostTracker
    ) -> None:
        try:
            self._history.update_run(
                job.run_id, status=status, error=error,
                finished_at=_utcnow(), cost=_normalize_cost(tracker.summary()),
            )
        except Exception:  # pragma: no cover - history failures must not crash
            self._log.exception("run %s: failed to persist terminal status", job.run_id)
