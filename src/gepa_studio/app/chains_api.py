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


class ChainBudgetBody(BaseModel):
    max_cost_usd: Optional[float] = None
    max_calls: Optional[int] = None
    max_metric_calls: Optional[int] = None

    model_config = {"extra": "forbid"}


class ChainRunBody(BaseModel):
    """Body of POST /api/chains/{id}/runs.

    selection: {role: {connection_id, model_id}} — the default TASK role for
    steps without their own model_selector; providers is the legacy
    connection-only form (demo selectors work in demo mode).
    """

    mode: str = "CHAIN"
    selection: Optional[dict[str, dict]] = None
    providers: dict[str, str] = {}
    budget: Optional[ChainBudgetBody] = None
    confirm_paid: bool = False
    confirm_hash: Optional[str] = None
    resume: bool = False

    model_config = {"extra": "forbid"}


class ChainRunStubBody(ChainRunBody):
    """Deprecated alias kept so an old client body still parses."""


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
# POST /api/chains/{id}/runs — через общий RunManager (один активный запуск,
# stop, бюджеты, история). Исполнение цепочки — НЕ GEPA-оптимизация.
# ---------------------------------------------------------------------------

def start_chain_run_ctx(
    ctx, chain_id: str, body: Optional[ChainRunBody] = None,
    *, rerun_of: Optional[str] = None,
):
    """Start a chain run on the shared RunManager (used by HTTP routes)."""
    from . import bindings
    from .demo import DEMO_MODEL_ID, DEMO_ROLE_CONNECTIONS
    from gepa_studio.types import BudgetConfig

    store = _require_store(ctx)
    chain = _load_chain(store, chain_id)  # 404 for unknown chains
    body = body or ChainRunBody()
    if body.mode != "CHAIN":
        raise HTTPException(status_code=400, detail=(
            "Для запуска цепочки режим должен быть CHAIN."
        ))

    spec, _ = (
        _task_spec_and_classification(ctx, chain.task_id)
        if chain.task_id else (None, None)
    )
    problems = _chain_problems(ctx, chain, for_run=True)
    if problems:
        return JSONResponse(status_code=400, content={
            "detail": (
                "Цепочка не готова к запуску: исправьте проблемы и повторите."
            ),
            "problems": problems,
        })

    # -- Default TASK selection (steps without model_selector) ------------
    raw_selection = body.selection or {}
    if not isinstance(raw_selection, dict):
        raise HTTPException(status_code=400, detail=(
            "Некорректный формат выбора моделей: ожидается объект «роль — "
            "модель»."
        ))
    unknown = set(raw_selection) - {"task", "reflection", "evaluator"}
    if unknown:
        raise HTTPException(status_code=400, detail=(
            "Неизвестные роли моделей: " + ", ".join(sorted(unknown))
            + ". Доступны: task, reflection, evaluator."
        ))
    legacy = dict(body.providers or {})
    unknown_legacy = set(legacy) - {"task", "reflection", "evaluator"}
    if unknown_legacy:
        raise HTTPException(status_code=400, detail=(
            "Неизвестные роли провайдеров: "
            + ", ".join(sorted(unknown_legacy))
            + ". Доступны: task, reflection, evaluator."
        ))

    default_selection = raw_selection.get("task")
    if default_selection is None:
        legacy_selector = legacy.get("task")
        if legacy_selector:
            from .demo import is_demo_connection_id
            if legacy_selector == "demo" or is_demo_connection_id(legacy_selector):
                if not ctx.demo_mode:
                    raise HTTPException(status_code=400, detail=(
                        "Демо-провайдеры доступны только в деморежиме "
                        "(запуск приложения с --demo)."
                    ))
                default_selection = {
                    "connection_id": DEMO_ROLE_CONNECTIONS["task"],
                    "model_id": DEMO_MODEL_ID,
                }
            else:
                try:
                    cfg = ctx.connections.get(legacy_selector)
                except KeyError:
                    raise HTTPException(status_code=400, detail=(
                        "Подключение не найдено: выберите существующее "
                        "подключение или «demo» в деморежиме."
                    ))
                model_id = (cfg.default_model or "").strip()
                if not model_id:
                    entries = ctx.model_registry.list_models(cfg.id)
                    primary = next(
                        (e.model_id for e in entries if e.is_primary), None
                    )
                    model_id = primary or (entries[0].model_id if entries else "")
                if not model_id:
                    raise HTTPException(status_code=400, detail=(
                        "У подключения не выбрана модель: укажите "
                        "connection_id и model_id."
                    ))
                default_selection = {
                    "connection_id": legacy_selector,
                    "model_id": model_id,
                }
        elif ctx.demo_mode:
            default_selection = {
                "connection_id": DEMO_ROLE_CONNECTIONS["task"],
                "model_id": DEMO_MODEL_ID,
            }
        else:
            raise HTTPException(status_code=400, detail=(
                "Не выбрана модель для роли «task»: укажите подключение и "
                "модель (connection_id + model_id) для шагов без собственной "
                "модели."
            ))

    # -- Validate every used selector (gate included) ---------------------
    roles_plan: dict[str, dict] = {"task": default_selection}
    for step in chain.steps:
        if step.model_selector is not None:
            roles_plan["step:" + (step.step_id or step.title or "шаг")] = {
                "connection_id": step.model_selector.connection_id,
                "model_id": step.model_selector.model_id,
            }
    try:
        # Closed live gate is the first blocking reason for any real
        # selection: say that, not a secondary model-catalog detail.
        from .demo import is_demo_connection_id
        for selection in roles_plan.values():
            conn = selection.get("connection_id") if isinstance(selection, dict) else None
            if (
                isinstance(conn, str) and conn
                and not is_demo_connection_id(conn)
                and not bindings.live_calls_enabled(ctx)
            ):
                try:
                    ctx.connections.get(conn)
                except KeyError:
                    continue  # unknown connection → honest "not found" below
                raise bindings.LiveCallsDisabledError(
                    "Живые вызовы отключены: запуск на реальных подключениях "
                    "недоступен, пока облачный режим выключен (--enable-live)."
                )
        for selection in roles_plan.values():
            bindings.validate_selection(ctx, selection)
        budget_kwargs = _chain_budget_kwargs(body.budget)
        snapshot = bindings.plan_snapshot(
            ctx, mode="CHAIN", selection_by_role=roles_plan,
            budget=budget_kwargs, task_id=chain.task_id,
        )
    except bindings.BindingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    _chain_refuse_unknown_price(snapshot)
    if _snapshot_needs_confirmation(snapshot):
        if not body.confirm_paid:
            return JSONResponse(status_code=403, content={
                "detail": (
                    "Запуск затрагивает платные модели или модели с "
                    "неизвестной ценой. Подтвердите запуск "
                    "(confirm_paid=true и confirm_hash из плана)."
                ),
                "planned": snapshot,
            })
        if not body.confirm_hash:
            return JSONResponse(status_code=403, content={
                "detail": (
                    "Подтверждение устарело или не передано: подтвердите "
                    "актуальный план запуска (confirm_hash)."
                ),
                "planned": snapshot,
            })
        try:
            bindings.assert_confirmation(snapshot["hash"], body.confirm_hash)
        except bindings.BindingError as exc:
            return JSONResponse(status_code=409, content={
                "detail": str(exc), "planned": snapshot,
            })

    budget = BudgetConfig(**budget_kwargs)

    def resolver_factory(tracker):
        def resolve(selector):
            selection = selector if isinstance(selector, dict) else default_selection
            return bindings.resolve_provider(ctx, selection, tracker=tracker)
        return resolve

    params = {
        "mode": "CHAIN",
        "chain_id": chain.chain_id,
        "selection": roles_plan,
        "budget": budget_kwargs,
        "confirm_paid": bool(body.confirm_paid),
        "demo": ctx.demo_mode,
        "resume": bool(body.resume),
    }
    if rerun_of:
        params["rerun_of"] = rerun_of
    try:
        run_id = ctx.runs.start(
            task_id=chain.task_id or "",
            mode="CHAIN",
            demo=ctx.demo_mode,
            spec=spec,
            budget=budget,
            params=params,
            runner_kind="chain",
            chain=chain,
            provider_resolver=_DeferredResolver(resolver_factory),
            resume=bool(body.resume),
        )
    except Exception as exc:
        name = type(exc).__name__
        if name == "ActiveRunExistsError":
            return JSONResponse(status_code=409, content={"detail": (
                "Уже выполняется другой запуск: одновременно возможен "
                "только один. Дождитесь завершения или остановите его."
            )})
        if name == "ChainsUnavailableError":
            raise HTTPException(status_code=501, detail=str(exc))
        raise
    content = {"run_id": run_id}
    if rerun_of:
        content["rerun_of"] = rerun_of
    return JSONResponse(status_code=202, content=content)


@chains_router.post("/api/chains/{chain_id}/runs")
def api_start_chain_run(chain_id: str, request: Request,
                        body: Optional[ChainRunBody] = None):
    return start_chain_run_ctx(_context(request), chain_id, body)


class _DeferredResolver:
    """Resolver whose tracker is supplied by the worker at run time.

    RunManager builds the CostTracker inside the worker thread; the resolver
    passed to ChainExecutor must use THAT tracker (one tracker per run).
    """

    def __init__(self, factory):
        self._factory = factory
        self._resolved = None

    def bind(self, tracker):
        self._resolved = self._factory(tracker)
        return self._resolved

    def __call__(self, selector):
        if self._resolved is None:
            raise RuntimeError("resolver used before tracker binding")
        return self._resolved(selector)


def _chain_budget_kwargs(budget: Optional[ChainBudgetBody]) -> dict:
    kwargs: dict = {}
    if budget is None:
        return kwargs
    if budget.max_cost_usd is not None:
        if budget.max_cost_usd < 0:
            raise HTTPException(status_code=400, detail=(
                "Лимит стоимости не может быть отрицательным."
            ))
        kwargs["max_cost_usd"] = float(budget.max_cost_usd)
    if budget.max_calls is not None:
        if budget.max_calls < 0:
            raise HTTPException(status_code=400, detail=(
                "Лимит вызовов не может быть отрицательным."
            ))
        kwargs["max_calls"] = int(budget.max_calls)
    if budget.max_metric_calls is not None and budget.max_metric_calls < 1:
        raise HTTPException(status_code=400, detail=(
            "max_metric_calls должен быть целым числом не меньше 1."
        ))
    return kwargs


def _snapshot_needs_confirmation(snapshot: dict) -> bool:
    """True when any planned real role has a DECLARED price above zero."""
    for item in snapshot.get("roles", []):
        if item.get("demo"):
            continue
        if item.get("price_state") != "declared":
            continue
        if (item.get("price_input") or 0) > 0:
            return True
        if (item.get("price_output") or 0) > 0:
            return True
    return False


def _chain_refuse_unknown_price(snapshot: dict) -> None:
    """Block the launch when a real model has no declared tariff."""
    unknown = [
        item for item in snapshot.get("roles", [])
        if not item.get("demo") and item.get("price_state") != "declared"
    ]
    if not unknown:
        return
    names = ", ".join(
        f"{item.get('role')} ({item.get('model_id')})" for item in unknown
    )
    raise HTTPException(status_code=400, detail=(
        "Запуск заблокирован: цена модели неизвестна и не считается "
        f"бесплатной (роли: {names}). Укажите объявленную цену в подключении "
        "или выберите модель с известным тарифом."
    ))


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
