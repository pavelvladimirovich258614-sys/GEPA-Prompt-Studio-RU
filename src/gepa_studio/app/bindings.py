"""Model binding resolution (workstream C): selections -> runtime providers.

Single place that maps a (connection_id, model_id) selection to a runtime
provider and describes what a launch will use:

- :func:`available_choices` — every selectable (connection, model) pair for
  the launch UI, with honest metadata (adapter support, declared prices);
- :func:`resolve_provider` — validate a selection and build the provider
  through the EXISTING factory (``gepa_studio.factory.build_provider``);
  no second provider mechanism is introduced;
- :func:`plan_snapshot` / :func:`assert_confirmation` — a launch plan the UI
  can show and confirm; the confirmation hash guards against changing
  settings between "preview" and "launch";
- the live gate: real connections are refused unless live calls are enabled
  (env ``GEPA_STUDIO_ENABLE_LIVE=1``); demo selections are unaffected.

All Russian user-facing messages live here so the API layer stays thin.
"""

from __future__ import annotations

import json


__all__ = [
    "BindingError",
    "LiveCallsDisabledError",
    "LIVE_CALLS_ENABLED",
    "live_calls_enabled",
    "available_choices",
    "validate_selection",
    "resolve_provider",
    "resolve_role_provider",
    "plan_snapshot",
    "assert_confirmation",
    "make_provider_resolver",
]

# ---------------------------------------------------------------------------
# Live gate
# ---------------------------------------------------------------------------

#: Default of the live gate. Real provider calls are allowed only when the
#: app explicitly enables them (the app layer owns the exact wiring; the
#: environment variable is honoured so an operator can turn calls on without
#: code changes). Default: DISABLED.
LIVE_CALLS_ENABLED = False

_ENV_LIVE_FLAG = "GEPA_STUDIO_ENABLE_LIVE"

# The fastapi imports live here (module level) because the route handlers
# annotate their parameters with them: a lazy import inside a function would
# make the annotations unresolvable for FastAPI's dependency injection.
try:
    from fastapi import HTTPException, Request  # noqa: F401
except ImportError:  # pragma: no cover - fastapi is an app-level dependency
    HTTPException = None
    Request = None


def live_calls_enabled(context: Any = None) -> bool:
    """Whether live provider calls are allowed for this app.

    Resolution order (first non-empty wins):
    1. an explicit ``live_calls_enabled`` attribute on the app context
       (create_app sets it from its own configuration);
    2. the environment variable ``GEPA_STUDIO_ENABLE_LIVE`` == "1";
    3. the module default (``False``).
    """
    value = getattr(context, "live_calls_enabled", None)
    if isinstance(value, bool):
        return value
    import os

    raw = str(os.environ.get(_ENV_LIVE_FLAG, "")).strip().lower()
    return raw in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------

class BindingError(RuntimeError):
    """A selection cannot be used for a run (Russian message inside)."""


class LiveCallsDisabledError(BindingError):
    """Real connections require the live gate; it is closed (RU message)."""


# ---------------------------------------------------------------------------
# available_choices
# ---------------------------------------------------------------------------

def available_choices(context: Any) -> list[dict]:
    """Every selectable (connection, model) pair for the launch UI.

    Returns a list of dicts with the keys::

        connection_id, connection_name, model_id,
        enabled            — the CONNECTION is enabled,
        model_enabled      — the model entry is enabled,
        is_primary, roles, demo, adapter_supported,
        price_state        — 'declared' | 'unknown',
        price_input_per_1m, price_output_per_1m.

    Demo connections are included when the app runs in demo mode (marked
    ``demo=True``). Disabled entries are listed too — the UI greys them out;
    resolve refuses them with a Russian error, so a stale selection can
    never run silently.
    """
    choices: list[dict] = []
    if getattr(context, "demo_mode", False):
        choices.extend(_demo_choices())
    for cfg in _configured_connections(context):
        for entry in _connection_model_entries(context, cfg):
            choices.append(_choice_from_model(cfg, entry))
    return choices


def _demo_choices() -> list[dict]:
    """Choices of the virtual demo connections."""
    from .demo import DEMO_MODEL_ID, DEMO_ROLE_CONNECTIONS

    titles = {
        "task": "ДЕМО: модель задачи (подменная)",
        "reflection": "ДЕМО: модель рефлексии (подменная)",
        "evaluator": "ДЕМО: модель оценки (подменная)",
    }
    choices = []
    for role in ("task", "reflection", "evaluator"):
        choices.append({
            "connection_id": DEMO_ROLE_CONNECTIONS[role],
            "connection_name": titles[role],
            "model_id": DEMO_MODEL_ID,
            "enabled": True,
            "model_enabled": True,
            "is_primary": True,
            "roles": [role],
            "demo": True,
            "adapter_supported": True,
            "price_state": "declared",
            "price_input_per_1m": 0.0,
            "price_output_per_1m": 0.0,
        })
    return choices


def _configured_connections(context: Any) -> list:
    """All connections of the store, in stable (id) order."""
    infos = sorted(context.connections.list(), key=lambda info: info.id)
    return [context.connections.get(info.id) for info in infos]


def _connection_model_entries(context: Any, cfg) -> list:
    """Model registry entries of one connection, in stable order.

    The registry lives on the app context; connections without registered
    models simply have no choices yet (models are added explicitly).
    """
    registry = getattr(context, "model_registry", None)
    if registry is None:
        return []
    return sorted(registry.list_models(cfg.id), key=lambda entry: entry.model_id)


def _choice_from_model(cfg, entry) -> dict:
    return {
        "connection_id": cfg.id,
        "connection_name": cfg.name,
        "model_id": entry.model_id,
        "enabled": bool(cfg.enabled),
        "model_enabled": bool(entry.enabled),
        "is_primary": bool(entry.is_primary),
        "roles": sorted(entry.roles),
        "demo": False,
        "adapter_supported": _adapter_supported(cfg),
        "price_state": _price_state_for(cfg, entry.model_id, entry),
        "price_input_per_1m": _price_input_for(cfg, entry.model_id, entry),
        "price_output_per_1m": _price_output_for(cfg, entry.model_id, entry),
        "context_window": entry.context_window,
        "context_source": entry.context_source,
    }


#: Providers without an adapter in this build: adding a key does NOT make
#: them work (the UI must not offer them as runnable targets).
_NO_ADAPTER_PROVIDERS = frozenset({"gigachat", "yandexgpt"})


def _adapter_supported(cfg) -> bool:
    return (cfg.provider or "").strip().lower() not in _NO_ADAPTER_PROVIDERS


_ADAPTER_NOTE_RU = (
    "Проприетарный протокол: адаптер не реализован, запуск невозможен "
    "(добавление ключа не делает провайдер рабочим)."
)


def _price_state_for(cfg, model_id: str, entry=None) -> str:
    return "declared" if _declared_price(cfg, model_id, entry) is not None else "unknown"


def _price_input_for(cfg, model_id: str, entry=None) -> Optional[float]:
    price = _declared_price(cfg, model_id, entry)
    return price[0] if price else None


def _price_output_for(cfg, model_id: str, entry=None) -> Optional[float]:
    price = _declared_price(cfg, model_id, entry)
    return price[1] if price else None


def _declared_price(cfg, model_id: str, entry=None):
    """Declared (input, output) tariff for ONE model, or None.

    Uses the SAME resolution as the factory (resolve_model_tariff): the
    model's own saved prices → the connection tariff only for its default
    model → the declared per-model catalog. A connection default model's
    tariff is never inherited by another model.
    """
    from gepa_studio.factory import resolve_model_tariff

    p_in, p_out, _, _ = resolve_model_tariff(cfg, model_id, entry)
    if p_in is None or p_out is None:
        return None
    return (p_in, p_out)


# ---------------------------------------------------------------------------
# resolve_provider
# ---------------------------------------------------------------------------

def validate_selection(context: Any, selection: Any, *, check_gate: bool = True) -> dict:
    """Validate one (connection_id, model_id) selection without building.

    Returns honest metadata for the plan/UI: connection_id, connection_name,
    model_id, demo, adapter_supported, price_state, price_input_per_1m,
    price_output_per_1m. Raises :class:`BindingError` (Russian message) for
    any unusable selection: unknown/disabled connection, unregistered or
    disabled model, unsupported adapter, demo outside demo mode, and the
    live gate for real connections.
    """
    if not isinstance(selection, dict):
        raise BindingError(
            "Некорректное описание модели: ожидается объект с полями "
            "connection_id и model_id."
        )
    connection_id = selection.get("connection_id")
    model_id = selection.get("model_id")
    if not isinstance(connection_id, str) or not connection_id.strip():
        raise BindingError("Не выбрано подключение для запуска.")
    if not isinstance(model_id, str) or not model_id.strip():
        raise BindingError("Не выбрана модель (Model ID) для запуска.")

    if _is_demo_selection(connection_id):
        _require_demo_mode(context)
        from .demo import DEMO_MODEL_ID

        if model_id != DEMO_MODEL_ID:
            raise BindingError(
                "Модель не найдена в каталоге этого подключения: "
                "у демо-подключения одна подменная модель."
            )
        return {
            "connection_id": connection_id,
            "connection_name": "Демо-подключение (подменная модель)",
            "model_id": model_id,
            "demo": True,
            "adapter_supported": True,
            "price_state": "declared",
            "price_input_per_1m": 0.0,
            "price_output_per_1m": 0.0,
        }

    cfg = _connection_or_raise(context, connection_id)
    if not cfg.enabled:
        raise BindingError(
            "Подключение отключено: включите его в разделе «Провайдеры и модели» "
            "или выберите другое подключение."
        )
    entry = _registered_model_or_raise(context, cfg, model_id)
    if entry is not None and not entry.enabled:
        raise BindingError(
            f"Модель «{model_id}» отключена: включите её или выберите другую."
        )

    # Adapter support first: a clear message instead of a runtime failure.
    if not _adapter_supported(cfg):
        raise BindingError(
            "Запуск невозможен: провайдер этого подключения не поддерживается "
            "(добавление ключа не делает его рабочим)."
        )

    # The live gate: real calls are refused until the app enables them.
    # Checked BEFORE the model catalog: with live calls disabled the model
    # registration cannot change the answer, and the honest reason is the
    # closed gate. Plan previews describe the plan WITHOUT requiring the
    # gate (check_gate=False); a real launch always checks it.
    if check_gate and not live_calls_enabled(context):
        raise LiveCallsDisabledError(
            "Живые вызовы отключены: запуск на реальных подключениях "
            "недоступен, пока облачный режим выключен (--enable-live)."
        )

    return {
        "connection_id": cfg.id,
        "connection_name": cfg.name,
        "model_id": model_id,
        "demo": False,
        "adapter_supported": True,
        "price_state": _price_state_for(cfg, model_id, entry),
        "price_input_per_1m": _price_input_for(cfg, model_id, entry),
        "price_output_per_1m": _price_output_for(cfg, model_id, entry),
        "context_window": entry.context_window if entry is not None else None,
        "context_source": entry.context_source if entry is not None else None,
    }


def resolve_provider(
    context: Any,
    selection: Any,
    *,
    tracker: Any,
    role: str = "task",
    timeout_override: Optional[float] = None,
):
    """Validate a selection and build the provider (through the factory).

    ``selection``: {"connection_id": str, "model_id": str}. Raises
    :class:`BindingError` (Russian message) when the selection is unusable;
    a demo connection is allowed only in demo mode. The concrete model entry
    (its tariff/limits/enabled flag) and the test transport hook are passed
    to the existing factory — no second provider mechanism is introduced.
    """
    from .demo import is_demo_connection_id

    if not isinstance(selection, dict):
        raise BindingError(
            "Некорректное описание модели: ожидается объект с полями "
            "connection_id и model_id."
        )
    connection_id = selection.get("connection_id")
    if isinstance(connection_id, str) and is_demo_connection_id(connection_id):
        validate_selection(context, selection)
        return _build_demo_provider(context, connection_id, tracker)

    meta = validate_selection(context, selection)
    cfg = _connection_or_raise(context, meta["connection_id"])
    entry = _registered_model_or_raise(context, cfg, meta["model_id"])

    from gepa_studio.factory import build_provider

    transport = async_transport = None
    transport_factory = getattr(context, "provider_transport_factory", None)
    if callable(transport_factory):
        transport = transport_factory()
        async_transport = transport_factory()

    try:
        build_kwargs = {}
        if timeout_override is not None:
            build_kwargs["timeout_override"] = timeout_override
        provider = build_provider(
            cfg, context.connections, tracker=tracker,
            model=meta["model_id"], model_entry=entry,
            transport=transport, async_transport=async_transport,
            **build_kwargs,
        )
    except Exception as exc:
        raise BindingError(
            "Не удалось подготовить провайдера: " + _ru_build_error(exc)
        ) from exc
    return provider


def resolve_role_provider(context: Any, role: str, selection: Any, *, tracker: Any):
    """Role-first alias of :func:`resolve_provider` (readability at call sites)."""
    return resolve_provider(context, selection, tracker=tracker, role=role)


def _require_demo_mode(context: Any) -> None:
    if getattr(context, "demo_mode", False):
        return
    raise BindingError(
        "Демо-подключения доступны только в деморежиме приложения "
        "(запуск с --demo)."
    )


def _connection_or_raise(context: Any, connection_id: str):
    """The stored connection config; an unknown id is a Russian error."""
    try:
        return context.connections.get(connection_id)
    except KeyError:
        raise BindingError(
            "Подключение не найдено: выберите существующее подключение."
        ) from None


def _build_demo_provider(context: Any, connection_id: str, tracker: Any):
    """The demo provider for ONE role (built through the demo module)."""
    from .demo import DEMO_ROLE_CONNECTIONS, build_demo_providers

    role_by_connection = {
        demo_id: role for role, demo_id in DEMO_ROLE_CONNECTIONS.items()
    }
    role = role_by_connection.get(connection_id)
    if role is None:  # pragma: no cover - guarded by _is_demo_selection
        raise BindingError("Неизвестное демо-подключение.")
    providers = build_demo_providers(budget=tracker.budget, tracker=tracker)
    return providers[role]


def _registered_model_or_raise(context: Any, cfg, model_id: str):
    registry = getattr(context, "model_registry", None)
    if registry is None:  # pragma: no cover - the app always has a registry
        return None
    try:
        return registry.get(cfg.id, model_id)
    except KeyError:
        raise BindingError(
            f"Модель «{model_id}» не найдена в каталоге этого подключения: "
            "добавьте её (раздел «Модели») перед запуском."
        ) from None


def _is_demo_selection(connection_id: str) -> bool:
    from .demo import is_demo_connection_id

    return is_demo_connection_id(connection_id)


def _ru_build_error(exc: Exception) -> str:
    text = str(exc).lower()
    if "disabled" in text:
        return "модель или подключение отключены."
    return "проверьте настройки подключения."


# ---------------------------------------------------------------------------
# plan_snapshot / assert_confirmation
# ---------------------------------------------------------------------------

def plan_snapshot(
    context: Any,
    mode: str,
    selection_by_role: Optional[dict] = None,
    budget: Optional[dict] = None,
    task_id: Optional[str] = None,
) -> dict:
    """Describe what a launch will use — WITHOUT secrets.

    ``selection_by_role``: {role: {"connection_id", "model_id"}}. The returned
    snapshot lists every planned role with its resolved model, the honest
    price state and the confirmation hash. Nothing here is a guarantee: the
    notes spell out what the app cannot promise.
    """
    selections = dict(selection_by_role or {})
    roles: list[dict] = []
    for role in sorted(selections):
        selection = selections[role] or {}
        connection_id = selection.get("connection_id") or ""
        model_id = selection.get("model_id") or ""
        meta = validate_selection(context, selection, check_gate=False)
        roles.append({
            "role": role,
            "connection_id": meta["connection_id"],
            "connection_name": meta["connection_name"],
            "model_id": meta["model_id"],
            "demo": bool(meta.get("demo")),
            "price_state": meta["price_state"],
            "price_input": meta["price_input_per_1m"],
            "price_output": meta["price_output_per_1m"],
            "enabled": True,
        })
    snapshot = {
        "roles": roles,
        "budget": dict(budget or {}),
        "mode": mode,
        "demo": bool(context.demo_mode),
        "notes": _plan_notes(),
        "hash": "",
    }
    snapshot["hash"] = _confirmation_hash(snapshot)
    return snapshot


def _plan_notes() -> list[str]:
    return [
        "Гарантированного жёсткого лимита нет: счёт выставляет провайдер "
        "по факту использования.",
        "Неизвестная цена блокирует вызов: модель с неопределённым "
        "тарифом не вызывается автоматически.",
        "Запуск на реальных подключениях возможен только при включённом "
        "облачном режиме (--enable-live).",
    ]


def _confirmation_hash(snapshot: dict) -> str:
    """Deterministic hash of the launch-relevant settings (stable JSON)."""
    import hashlib

    payload = json.dumps(
        {
            "roles": [
                {
                    "role": item["role"],
                    "connection_id": item["connection_id"],
                    "model_id": item["model_id"],
                    "price_state": item["price_state"],
                    "demo": bool(item.get("demo")),
                }
                for item in snapshot["roles"]
            ],
            "budget": snapshot["budget"],
            "mode": snapshot["mode"],
            "demo": snapshot["demo"],
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def assert_confirmation(snapshot_hash: str, confirm_hash: Any) -> None:
    """Raise when the user's confirmation does not match the current plan.

    The UI confirms the settings it SAW; if anything changed since (a key,
    a connection, the selection), the hash differs and the launch is
    refused — the user re-confirms the fresh settings instead.
    """
    if confirm_hash != snapshot_hash:
        raise BindingError(
            "Настройки изменились, подтвердите запуск заново: план запуска "
            "не совпадает с подтверждённым."
        )


def make_provider_resolver(context: Any, *, tracker: Any):
    """Callable(selection) -> provider, for executors that resolve lazily.

    Used by the chain run: every step names its model, the executor calls
    this to build the matching provider (validated, through the factory).
    """
    def resolver(selection):
        return resolve_provider(context, selection, tracker=tracker)
    return resolver


# ---------------------------------------------------------------------------
# HTTP routes (the coordinator mounts this router into the app)
# ---------------------------------------------------------------------------

def register_launch_routes(app) -> None:
    """Register the launch endpoints on the FastAPI app.

    - GET /api/launch/choices — selectable (connection, model) pairs;
    - GET /api/launch/preview — the launch plan for a selection (no state
      change: a GET never mutates).

    The routes read the SAME app context as the rest of the app and never
    return secret values.
    """
    from fastapi import APIRouter

    router = APIRouter(tags=["launch"])

    @router.get("/api/launch/choices")
    def launch_choices(request: Request):
        context = request.app.state.context
        return {"choices": available_choices(context)}

    @router.get("/api/launch/preview")
    def launch_preview(request: Request, task_id: str = "", mode: str = "QUICK"):
        context = request.app.state.context
        if not task_id:
            raise HTTPException(status_code=400, detail=(
                "Укажите задачу: параметр task_id обязателен."
            ))
        snapshot = plan_snapshot(context, mode=mode, selection_by_role={})
        return snapshot

    app.include_router(router)
