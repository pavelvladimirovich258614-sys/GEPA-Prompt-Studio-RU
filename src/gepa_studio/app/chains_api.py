"""Chains API (workstream B, contract .dev_contracts3.md §B/§5).

Routes (mounted by the coordinator via register(app); the app-level
middleware already requires X-Studio-Request: 1 on every mutation and
checks Host/Origin for everything):

- POST   /api/chains                {task_id?, title?, steps?, autodecompose?} → 201
- GET    /api/chains?task_id=       brief list (store-provided records)
- GET    /api/chains/{chain_id}     full chain (steps included)
- PUT    /api/chains/{chain_id}     full edit of title and/or steps (with validation)
- DELETE /api/chains/{chain_id}
- POST   /api/chains/{chain_id}/validate   {for_run?} → {ok, problems: [RU]}
- POST   /api/chains/{chain_id}/runs       HONEST STUB → 501: starting chains
         through the shared RunManager is the coordinator's integration
         (§C2); this build creates NO worker of its own. Tests execute
         ChainExecutor directly.

Persistence codes against the ChainStore protocol (chains/store.py): the
store is ``app.state.context.history`` once workstream A lands the chains
table on HistoryStore. Until then every endpoint answers 501 with a Russian
explanation instead of crashing (the executor and the model layer work
independently of storage).

Honesty rules: autodecompose is TEMPLATE decomposition (origin=template,
never called model analysis); chain execution is not GEPA-optimization and
this API performs no provider calls at all.
"""

from __future__ import annotations

from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

from gepa_studio.chains import (
    Chain,
    ChainStep,
    ModelSelector,
    new_chain_id,
    new_step_id,
    template_decompose,
    validate_chain,
)
from gepa_studio.chains.store import missing_chain_methods

__all__ = ["chains_router", "register_chains_routes", "register"]

chains_router = APIRouter(tags=["chains"])

_STORE_501_DETAIL = (
    "Хранилище цепочек ещё не подключено: таблица chains появится в истории "
    "(исполнитель A). Модель, декомпозиция, валидация и исполнитель цепочек "
    "уже работают — API хранения заработает после интеграции."
)

_RUNS_501_DETAIL = (
    "Запуск цепочек пока не подключён к общему менеджеру запусков "
    "(интеграция координатора). В этой сборке запуск не выполняется и "
    "вызовов провайдера нет: используйте проверку цепочки "
    "(POST /api/chains/{id}/validate)."
)


# ---------------------------------------------------------------------------
# Body models (unknown fields → 400, not silence)
# ---------------------------------------------------------------------------

class ModelSelectorBody(BaseModel):
    connection_id: str
    model_id: str

    model_config = {"extra": "forbid"}


class StepBody(BaseModel):
    step_id: Optional[str] = None
    title: str = ""
    goal: str = ""
    prompt_text: str = ""
    prompt_version_id: Optional[str] = None
    input_mode: str = "literal"
    input_value: Optional[str] = None
    from_step: Optional[str] = None
    expected_format: str = ""
    model_selector: Optional[ModelSelectorBody] = None

    model_config = {"extra": "forbid"}


class ChainCreateBody(BaseModel):
    task_id: Optional[str] = None
    title: Optional[str] = None
    steps: Optional[list[StepBody]] = None
    autodecompose: bool = False

    model_config = {"extra": "forbid"}


class ChainUpdateBody(BaseModel):
    title: Optional[str] = None
    steps: Optional[list[StepBody]] = None

    model_config = {"extra": "forbid"}


class ValidateBody(BaseModel):
    for_run: bool = False

    model_config = {"extra": "forbid"}


class ChainRunStubBody(BaseModel):
    """Placeholder body of POST /api/chains/{id}/runs (coordinator wires the
    real one: mode CHAIN, providers, budget, confirm — §C2). Extra fields
    are tolerated (ignored) so the future body shape reaches the stub."""

    mode: str = "CHAIN"


# ---------------------------------------------------------------------------
# Shared helpers (self-contained: no imports from main.py)
# ---------------------------------------------------------------------------

def _context(request: Request):
    return request.app.state.context


def _require_store(ctx) -> Any:
    """The chain-capable store, or an honest 501 (pre-integration state)."""
    store = getattr(ctx, "history", None)
    missing = missing_chain_methods(store) if store is not None else None
    if store is None or missing:
        raise HTTPException(status_code=501, detail=_STORE_501_DETAIL)
    return store


def _load_chain(store: Any, chain_id: str) -> Chain:
    row = store.get_chain(chain_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Цепочка не найдена.")
    return Chain.from_dict(row)


def _validation_400(problems: list[str]) -> JSONResponse:
    """400 with the full Russian problem list (validate-then-apply)."""
    return JSONResponse(status_code=400, content={
        "detail": "Цепочка не прошла проверку: исправьте проблемы и повторите.",
        "problems": problems,
    })


def _steps_from_body(steps: Optional[list[StepBody]]) -> list[ChainStep]:
    built: list[ChainStep] = []
    for item in steps or []:
        selector = None
        if item.model_selector is not None:
            # Demo connection ids (demo-task/...) are LEGITIMATE step
            # selectors in demo mode (the coordinator builds demo providers
            # for them); in a normal mode an unknown connection is caught by
            # validation with the real store, never here.
            selector = ModelSelector(
                connection_id=item.model_selector.connection_id.strip(),
                model_id=item.model_selector.model_id.strip(),
            )
        built.append(ChainStep(
            step_id=(item.step_id or "").strip() or new_step_id(),
            title=item.title.strip(),
            goal=item.goal.strip(),
            prompt_text=item.prompt_text,
            prompt_version_id=item.prompt_version_id,
            input_mode=item.input_mode,
            input_value=item.input_value,
            from_step=item.from_step,
            expected_format=item.expected_format,
            model_selector=selector,
        ))
    return built


def _task_spec_and_classification(ctx, task_id: str):
    """(TaskSpec, TaskClassification | None) of a task, or (None, None)."""
    state_dict: Optional[dict] = None
    try:
        from .schemas import state_to_dict

        state = ctx.tasks.get(task_id)
        state_dict = state_to_dict(state)
    except KeyError:
        state_dict = None
    if state_dict is None:
        # The history store may not be chain-capable yet, and tasks live
        # there only after snapshots are saved: a store without get_task
        # simply means "task not found here".
        get_task = getattr(ctx.history, "get_task", None)
        row = get_task(task_id) if callable(get_task) else None
        state_dict = (row or {}).get("state") or None
    if state_dict is None:
        return None, None
    from .schemas import classification_from_state_dict, spec_from_state_dict

    spec = spec_from_state_dict(state_dict)
    classification = classification_from_state_dict(state_dict)
    return spec, classification


def _chain_response(chain: Chain, row: Optional[dict] = None) -> dict:
    """Full chain dict; the store row's run-status (if any) is preserved."""
    payload = chain.to_dict()
    if row is not None and row.get("status") is not None:
        payload["status"] = row.get("status")
    if row is not None and row.get("error") is not None:
        payload["last_run_error"] = row.get("error")
    return payload


def _chain_problems(ctx, chain: Chain, *, for_run: bool = False) -> list[str]:
    """Validation problems for the app context (selector store included
    outside demo mode; task spec included when the chain references one)."""
    store_for_selectors = None if ctx.demo_mode else ctx
    task_spec = None
    if chain.task_id:
        task_spec, _ = _task_spec_and_classification(ctx, chain.task_id)
    return validate_chain(
        chain, task_spec=task_spec, store=store_for_selectors, for_run=for_run
    )


# ---------------------------------------------------------------------------
# POST /api/chains — create (manual steps or template autodecompose)
# ---------------------------------------------------------------------------

@chains_router.post("/api/chains", status_code=201)
def api_create_chain(body: ChainCreateBody, request: Request):
    ctx = _context(request)
    store = _require_store(ctx)
    if body.autodecompose and body.steps:
        raise HTTPException(status_code=400, detail=(
            "Передайте либо шаги (steps), либо автодекомпозицию "
            "(autodecompose=true) — но не оба сразу."
        ))
    if not body.autodecompose and not body.steps:
        raise HTTPException(status_code=400, detail=(
            "Цепочку нужно создать из шагов (steps) или автодекомпозицией "
            "подготовленной задачи (autodecompose=true)."
        ))

    if body.autodecompose:
        task_id = (body.task_id or "").strip()
        if not task_id:
            raise HTTPException(status_code=400, detail=(
                "Для автодекомпозиции нужна задача: передайте task_id "
                "подготовленной задачи."
            ))
        spec, classification = _task_spec_and_classification(ctx, task_id)
        if spec is None:
            raise HTTPException(status_code=404, detail="Задача не найдена.")
        # TEMPLATE decomposition (origin=template): fixed Russian templates,
        # no network, no model output — никогда не модельный анализ.
        chain = template_decompose(spec, classification)
        chain.task_id = task_id
        if body.title and body.title.strip():
            chain.title = body.title.strip()
    else:
        steps = _steps_from_body(body.steps)
        title = (body.title or "").strip()
        chain = Chain(
            chain_id=new_chain_id(),
            title=title,
            steps=steps,
            task_id=(body.task_id or "").strip() or None,
        )

    problems = _chain_problems(ctx, chain)
    if problems:
        return _validation_400(problems)
    chain.touch()
    store.save_chain(chain.to_dict())
    return _chain_response(chain, store.get_chain(chain.chain_id))


# ---------------------------------------------------------------------------
# GET /api/chains (+task filter), GET /api/chains/{id}
# ---------------------------------------------------------------------------

@chains_router.get("/api/chains")
def api_list_chains(request: Request, task_id: Optional[str] = None):
    ctx = _context(request)
    store = _require_store(ctx)
    return {"chains": store.list_chains(task_id=task_id or None)}


@chains_router.get("/api/chains/{chain_id}")
def api_get_chain(chain_id: str, request: Request):
    ctx = _context(request)
    store = _require_store(ctx)
    row = store.get_chain(chain_id)
    if row is None:
        raise HTTPException(status_code=404, detail="Цепочка не найдена.")
    return _chain_response(Chain.from_dict(row), row)


# ---------------------------------------------------------------------------
# PUT /api/chains/{id} — full edit of title and/or steps (order = list order)
# ---------------------------------------------------------------------------

@chains_router.put("/api/chains/{chain_id}")
def api_update_chain(chain_id: str, body: ChainUpdateBody, request: Request):
    ctx = _context(request)
    store = _require_store(ctx)
    chain = _load_chain(store, chain_id)
    results_were_present = any(
        (step.result_text or "").strip() for step in chain.steps
    )

    if body.title is not None:
        chain.title = body.title.strip()
    if body.steps is not None:
        # Steps are replaced wholesale and run-state is reset: a kept old
        # result would no longer belong to the (possibly edited) prompt.
        # Nothing is lost for the user: run results live in run history.
        chain.steps = _steps_from_body(body.steps)
    chain.touch()

    problems = _chain_problems(ctx, chain)
    if problems:
        return _validation_400(problems)
    store.save_chain(chain.to_dict())
    payload = _chain_response(chain, store.get_chain(chain_id))
    if body.steps is not None and results_were_present:
        payload["note"] = (
            "Редактирование сохранено; результаты прошлых прогонов шагов "
            "сброшены (они остаются в истории прогонов)."
        )
    return payload


# ---------------------------------------------------------------------------
# DELETE /api/chains/{id}
# ---------------------------------------------------------------------------

@chains_router.delete("/api/chains/{chain_id}")
def api_delete_chain(chain_id: str, request: Request):
    ctx = _context(request)
    store = _require_store(ctx)
    if store.get_chain(chain_id) is None:
        raise HTTPException(status_code=404, detail="Цепочка не найдена.")
    store.delete_chain(chain_id)
    return {"status": "deleted", "chain_id": chain_id}


# ---------------------------------------------------------------------------
# POST /api/chains/{id}/validate → {ok, problems}
# ---------------------------------------------------------------------------

@chains_router.post("/api/chains/{chain_id}/validate")
def api_validate_chain(chain_id: str, request: Request,
                       body: Optional[ValidateBody] = None):
    ctx = _context(request)
    store = _require_store(ctx)
    chain = _load_chain(store, chain_id)
    for_run = bool(body.for_run) if body is not None else False
    problems = _chain_problems(ctx, chain, for_run=for_run)
    return {"ok": not problems, "problems": problems}


# ---------------------------------------------------------------------------
# POST /api/chains/{id}/runs — HONEST STUB (no worker of our own)
# The coordinator wires this to the shared RunManager (§C2: one active run,
# stop, budgets, history). Until then: 501, zero provider calls.
# ---------------------------------------------------------------------------

@chains_router.post("/api/chains/{chain_id}/runs")
def api_start_chain_run(chain_id: str, request: Request,
                        body: Optional[ChainRunStubBody] = None):
    ctx = _context(request)
    store = _require_store(ctx)
    _load_chain(store, chain_id)  # 404 for unknown chains
    raise HTTPException(status_code=501, detail=_RUNS_501_DETAIL)


# ---------------------------------------------------------------------------
# Registration (the coordinator calls this from main.py: 2 lines)
# ---------------------------------------------------------------------------

def register_chains_routes(app, context=None) -> None:
    """Mount the chains router on the application.

    ``context`` is accepted for the contract signature register(app, context)
    but intentionally unused: every endpoint reads the fresh context from
    ``app.state.context`` per request (the same object either way).
    """
    del context  # endpoints read app.state.context per request
    app.include_router(chains_router)


#: Contract alias (.dev_contracts3.md names the registration hook register).
register = register_chains_routes
