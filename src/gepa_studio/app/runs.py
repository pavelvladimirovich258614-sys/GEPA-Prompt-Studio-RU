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
    "ChainsUnavailableError",
    "RUN_STATUS_QUEUED",
    "RUN_STATUS_RUNNING",
    "TERMINAL_RUN_STATUSES",
    "mark_interrupted_runs",
]

RUN_STATUS_QUEUED = "queued"
RUN_STATUS_RUNNING = "running"
TERMINAL_RUN_STATUSES = (
    "completed", "stopped_by_user", "stopped_by_budget", "error", "unsupported",
)

#: A run left in queued/running by a restart is interrupted: nothing will
#: ever finish it (the worker thread died with the process). The rerun is
#: an explicit user action, never automatic.
RUN_STATUS_INTERRUPTED = "interrupted"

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


class ChainsUnavailableError(RuntimeError):
    """gepa_studio.chains (workstream B) is not importable yet."""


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


def mark_interrupted_runs(history: HistoryStore) -> list[str]:
    """Flag runs left non-terminal by a restart as ``interrupted``.

    A queued/running record in a FRESH process means the app was restarted
    mid-run: its worker thread is gone and nothing will ever finish it.
    Marking it keeps the history honest (no phantom "running" rows) and the
    explicit rerun is the only way to continue. Returns the interrupted ids.
    """
    interrupted: list[str] = []
    for record in history.list_runs():
        if record.get("status") not in (RUN_STATUS_QUEUED, RUN_STATUS_RUNNING):
            continue
        history.update_run(
            record["run_id"],
            status=RUN_STATUS_INTERRUPTED,
            error=(
                "Приложение было перезапущено во время запуска; "
                "автоматический повтор не выполнялся."
            ),
        )
        interrupted.append(record["run_id"])
    return interrupted


@dataclass
class _Job:
    """Everything the worker thread needs; built once, immutable afterwards."""

    run_id: str
    task_id: str
    mode: str
    demo: bool
    seed_prompt_text: str = ""
    spec: Any = None
    classification: Any = None
    providers_factory: Optional[Callable[[CostTracker], dict]] = None
    budget: Optional[Any] = None
    max_metric_calls: Optional[int] = None
    run_dir: Optional[Path] = None
    stop_event: threading.Event = field(default_factory=threading.Event)
    runner_kind: str = "experiment"
    chain: Any = None
    provider_resolver: Any = None
    resume: bool = False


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
        seed_prompt_text: str = "",
        spec: Any = None,
        classification: Any = None,
        providers_factory: Optional[Callable[[CostTracker], dict]] = None,
        budget: Optional[BudgetConfig] = None,
        max_metric_calls: Optional[int] = None,
        params: Optional[dict] = None,
        runner_kind: str = "experiment",
        chain: Any = None,
        provider_resolver: Optional[Callable[[Any], Any]] = None,
        resume: bool = False,
    ) -> str:
        """Register and launch a run; returns its id.

        ``runner_kind``: "experiment" (default) or "chain" — a chain run is
        executed by the chains package (workstream B); the single active
        slot, stop handling and history recording are shared by both.

        Raises ActiveRunExistsError when a run is already active.
        """
        if runner_kind == "chain":
            self._require_chains_importable()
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
                stop_event=stop_event, runner_kind=runner_kind,
                chain=chain, provider_resolver=provider_resolver,
                resume=bool(resume),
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

    @staticmethod
    def _require_chains_importable() -> None:
        """Chain runs need the chains package; fail fast with a RU message."""
        try:
            import gepa_studio.chains.executor  # noqa: F401
        except ImportError as exc:
            raise ChainsUnavailableError(
                "Исполнитель цепочек (gepa_studio.chains) ещё не подключён: "
                "запуск цепочек недоступен до интеграции."
            ) from exc

    def rerun(self, run_id: str, *, providers_factory=None, spec_loader=None) -> str:
        """Re-launch a stored run as a NEW run (explicit action only).

        ``spec_loader(record)`` optionally resolves the run's inputs (spec,
        classification) for the new attempt; the old record is never
        modified. Raises KeyError when the run is unknown.
        """
        record = self._history.get_run(run_id)
        if record is None:
            raise KeyError(f"Unknown run_id: {run_id!r}")
        stored = dict(record.get("params") or {})
        budget_kwargs = stored.get("budget") or {}
        budget = BudgetConfig(**budget_kwargs) if isinstance(budget_kwargs, dict) and budget_kwargs else None
        spec = classification = None
        if spec_loader is not None:
            spec, classification = spec_loader(record) or (None, None)
        return self.start(
            task_id=record.get("task_id"),
            mode=record.get("mode"),
            demo=bool(record.get("demo")),
            seed_prompt_text=record.get("seed_prompt_text") or None,
            spec=spec,
            classification=classification,
            providers_factory=providers_factory,
            budget=budget,
            params={"rerun_of": record.get("run_id")},
            runner_kind="experiment",
        )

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
        tracker = CostTracker(budget=job.budget or BudgetConfig())
        try:
            self._mark_running(job.run_id)
            if job.runner_kind == "chain":
                result = self._run_chain(job, tracker)
            else:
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
        except ChainsUnavailableError as exc:
            self._finish(job, status="error", error=str(exc), tracker=tracker)
        except Exception as exc:
            # A model binding failure is a predictable user-facing error (RU
            # message), not an internal bug — surface it honestly.
            if type(exc).__name__ in ("BindingError", "ChainValidationError"):
                self._finish(job, status="error", error=str(exc), tracker=tracker)
                return
            self._log.exception("run %s failed with an unexpected error", job.run_id)
            self._finish(job, status="error", error=(
                "Внутренняя ошибка эксперимента. Подробности в журнале приложения."
            ), tracker=tracker)
        finally:
            with self._lock:
                if self._active is not None and self._active.run_id == job.run_id:
                    self._active = None

    def _run_chain(self, job: _Job, tracker: CostTracker):
        """Execute a chain run through the chains package (workstream B)."""
        from gepa_studio.chains.executor import ChainExecutor

        resolver = job.provider_resolver
        bind = getattr(resolver, "bind", None)
        if callable(bind):
            # One CostTracker per run: the resolver must see THIS tracker
            # (built inside the worker, not when the run was requested).
            bind(tracker)
        return ChainExecutor(
            stop_event=job.stop_event,
            tracker=tracker,
            task_provider_resolver=resolver,
            task_spec=job.spec,
            demo=job.demo,
        ).run(job.chain, skip_done=job.resume)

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
        chain_payload = self._chain_payload(job, result)
        if chain_payload is not None:
            result_payload["chain"] = chain_payload
            result_payload["claim_note"] = (
                "Выполнение цепочки шагов — не GEPA-оптимизация: каждый шаг — "
                "отдельный вызов модели по заданному промпту; результат "
                "предыдущего шага передаётся следующему как данные."
            )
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

    def _chain_payload(self, job: _Job, result: Any) -> Optional[dict]:
        """Persist chain step results (chain record + run payload).

        A failure to update the chain record must never hide the run result
        from history: it is logged and the run payload still carries the
        steps. Returns None for experiment runs.
        """
        to_dict = getattr(result, "to_dict", None)
        if job.runner_kind != "chain" or not callable(to_dict):
            return None
        try:
            payload = to_dict()
        except Exception:  # pragma: no cover - defensive
            self._log.exception("run %s: chain result serialization failed", job.run_id)
            return None
        if not isinstance(payload, dict):
            return None
        chain_id = payload.get("chain_id") or getattr(job.chain, "chain_id", None)
        payload["chain_id"] = chain_id
        payload["run_id"] = job.run_id
        try:
            self._history.update_chain_status(
                chain_id,
                status=str(payload.get("status") or "error"),
                steps_json=payload.get("steps") or [],
                error=payload.get("error"),
            )
        except Exception:
            self._log.exception(
                "run %s: failed to persist chain %s status", job.run_id, chain_id
            )
        return payload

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
