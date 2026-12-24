"""Manual model management API (task C, contract «Задача C» .dev_contracts2.md).

All endpoints operate on the EXISTING ModelRegistry (app.state.context.
model_registry) — no second registry is created, no external calls are made,
and there is no hidden GET /models import: manual management never confirms
availability, so it stays "unknown" until a real live check (which this build
does not perform).

Routes (mounted by the coordinator via register_models_routes(app); the app
level middleware already requires X-Studio-Request: 1 on every mutation):

- POST   /api/connections/{connection_id}/models
         {"model_id": str, "max_cost_usd": number|null} → 201 model entry
- PATCH  /api/connections/{connection_id}/models/{model_id}
         {"enabled"?: bool, "is_primary"?: bool, "max_cost_usd"?: number|null,
          "price_input_per_1m"?: number|null, "price_output_per_1m"?: number|null,
          "context_window"?: int|null, "context_source"?: str|null}
         (explicit null REMOVES the limit / RESETS the price or context to
         «unknown»; absent fields stay untouched). Price/context PATCH works
         for ANY model of the connection and never rewrites the connection's
         own tariff or other models.
- POST   /api/connections/{connection_id}/models/{model_id}/roles
         {"role": one of the 6 known roles, "assigned": bool}
- DELETE /api/connections/{connection_id}/models/{model_id}

Rules:
- demo connections are read-only → 400 «только для просмотра»;
- unknown connection/model → 404; invalid input → 400, Russian messages;
- registry.save() after EVERY successful mutation (persistence across restarts);
- errors are short sanitized Russian messages: {"detail": "..."}.
"""

import math
from datetime import datetime, timezone
from typing import Any, Optional

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from gepa_studio.types import ModelRole

from .demo import is_demo_connection_id

__all__ = ["models_router", "register_models_routes", "register"]

models_router = APIRouter(tags=["models"])

#: The exact known roles (ModelRole.values) accepted on the roles endpoint.
KNOWN_ROLE_VALUES = tuple(role.value for role in ModelRole)

_KNOWN_ROLES_RU = ", ".join(KNOWN_ROLE_VALUES)


class ModelCreateBody(BaseModel):
    model_id: str
    max_cost_usd: Optional[float] = None

    model_config = {"extra": "forbid"}  # unknown fields → 400, not silence


class ModelPatchBody(BaseModel):
    enabled: Optional[bool] = None
    is_primary: Optional[bool] = None
    max_cost_usd: Optional[float] = None
    # Per-model price/context (manual, declared by the user). Typed as Any
    # on purpose: the domain validation below must answer HTTP 422 with a
    # Russian message for EVERY invalid value (negative, NaN/Inf, bool,
    # fractional context window, string) — pydantic type errors would be
    # converted into a generic 400 by the app-level RequestValidationError
    # handler before this endpoint ever runs.
    price_input_per_1m: Any = None
    price_output_per_1m: Any = None
    context_window: Any = None
    context_source: Any = None

    model_config = {"extra": "forbid"}


class ModelRoleBody(BaseModel):
    role: str
    assigned: bool = True

    model_config = {"extra": "forbid"}


# ---------------------------------------------------------------------------
# Shared helpers (self-contained: no imports from main.py — that module is
# owned by another workstream and imports THIS one, so importing back would
# create a circular dependency).
# ---------------------------------------------------------------------------

def _context(request: Request):
    return request.app.state.context


def _reject_demo_connection(connection_id: str) -> None:
    if is_demo_connection_id(connection_id):
        raise HTTPException(status_code=400, detail=(
            "Демо-подключение доступно только для просмотра: изменить или "
            "удалить его нельзя."
        ))


def _require_connection(ctx, connection_id: str) -> None:
    try:
        ctx.connections.get(connection_id)
    except KeyError:
        raise HTTPException(status_code=404, detail="Подключение не найдено.")


def _require_model(ctx, connection_id: str, model_id: str):
    try:
        return ctx.model_registry.get(connection_id, model_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=(
            "Модель не найдена в каталоге этого подключения."
        ))


def _validate_limit(value: Optional[float]) -> None:
    if value is None:
        return
    if isinstance(value, bool) or not math.isfinite(value):
        raise HTTPException(status_code=400, detail=(
            "Лимит стоимости должен быть конечным числом."
        ))
    if value < 0:
        raise HTTPException(status_code=400, detail=(
            "Лимит стоимости не может быть отрицательным."
        ))


def _validate_price_422(value: Any, title: str) -> Optional[float]:
    """Per-model declared price per 1M tokens: finite number >= 0 or None."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise HTTPException(status_code=422, detail=(
            f"{title}: укажите число не меньше нуля или оставьте поле пустым."
        ))
    try:
        number = float(value)
    except (OverflowError, ValueError):
        raise HTTPException(status_code=422, detail=(
            f"{title}: значение слишком велико или некорректно."
        ))
    if not math.isfinite(number):
        raise HTTPException(status_code=422, detail=(
            f"{title}: значение должно быть конечным числом."
        ))
    if number < 0:
        raise HTTPException(status_code=422, detail=(
            f"{title} не может быть отрицательной."
        ))
    return number


def _validate_context_window_422(value: Any) -> Optional[int]:
    """Per-model context window: positive integer or None (unknown)."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise HTTPException(status_code=422, detail=(
            "Размер контекста модели должен быть положительным целым числом "
            "или null (не сообщается провайдером)."
        ))
    if value <= 0:
        raise HTTPException(status_code=422, detail=(
            "Размер контекста модели должен быть больше нуля."
        ))
    return int(value)


def _validate_context_source_422(value: Any) -> Optional[str]:
    """Context window provenance: short string or None (not reported)."""
    if value is None:
        return None
    if not isinstance(value, str):
        raise HTTPException(status_code=422, detail=(
            "Источник данных о контексте должен быть строкой или null."
        ))
    text = value.strip()
    if not text:
        return None
    if len(text) > 120:
        raise HTTPException(status_code=422, detail=(
            "Источник данных о контексте слишком длинный: не больше 120 символов."
        ))
    return text


def _ru_model_error(message: str) -> str:
    """Short Russian messages for ModelRegistry validation failures."""
    if "already registered" in message:
        return (
            "Эта модель уже есть в каталоге подключения: повторное "
            "добавление не требуется."
        )
    if "model_id is empty" in message:
        return "Укажите Model ID: идентификатор модели не может быть пустым."
    if "max_cost_usd must be >= 0" in message:
        return "Лимит стоимости не может быть отрицательным."
    return "Некорректные данные модели: проверьте параметры."


# ---------------------------------------------------------------------------
# POST /api/connections/{connection_id}/models — add a model manually
# ---------------------------------------------------------------------------

@models_router.post("/api/connections/{connection_id}/models", status_code=201)
def api_add_model(connection_id: str, body: ModelCreateBody, request: Request):
    ctx = _context(request)
    _reject_demo_connection(connection_id)
    _require_connection(ctx, connection_id)
    model_id = body.model_id.strip()
    if not model_id:
        raise HTTPException(status_code=400, detail=(
            "Укажите Model ID: идентификатор модели не может быть пустым."
        ))
    _validate_limit(body.max_cost_usd)
    try:
        entry = ctx.model_registry.add_model(
            connection_id,
            model_id,
            added_manually=True,
            max_cost_usd=body.max_cost_usd,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_ru_model_error(str(exc)))
    # Availability stays UNKNOWN: manual addition never confirms a live model.
    ctx.model_registry.save()
    return entry.public_dict()


# ---------------------------------------------------------------------------
# POST /api/connections/{connection_id}/models/{model_id}/roles
# The :path converter (review F2) keeps provider-qualified ids like
# "openai/gpt-4o" addressable: with a plain {model_id} the decoded slash made
# this request fall through to the PATCH/DELETE :path routes → 405 «Method
# Not Allowed». Declared BEFORE the other {model_id:path} routes so a literal
# "/roles" suffix never has to outrun them on partial matches.
# ---------------------------------------------------------------------------

@models_router.post("/api/connections/{connection_id}/models/{model_id:path}/roles")
def api_assign_role(connection_id: str, model_id: str, body: ModelRoleBody,
                    request: Request):
    ctx = _context(request)
    _reject_demo_connection(connection_id)
    _require_connection(ctx, connection_id)
    try:
        role = ModelRole(body.role)
    except ValueError:
        raise HTTPException(status_code=400, detail=(
            "Неизвестная роль модели. Доступные роли: "
            + ", ".join(KNOWN_ROLE_VALUES) + "."
        ))
    registry = ctx.model_registry
    _require_model(ctx, connection_id, model_id)
    if body.assigned:
        registry.assign_role(connection_id, model_id, role)
    else:
        registry.unassign_role(connection_id, model_id, role)
    registry.save()
    return registry.get(connection_id, model_id).public_dict()


# ---------------------------------------------------------------------------
# PATCH /api/connections/{connection_id}/models/{model_id}
# Validate-then-apply (review F5): every field is validated BEFORE any of
# them is applied — a PATCH that fails validation must not half-apply the
# valid-looking fields in memory (the next save() would persist the
# half-applied state).
# ---------------------------------------------------------------------------

@models_router.patch("/api/connections/{connection_id}/models/{model_id:path}")
def api_patch_model(connection_id: str, model_id: str, body: ModelPatchBody,
                    request: Request):
    ctx = _context(request)
    _reject_demo_connection(connection_id)
    _require_connection(ctx, connection_id)
    data = body.model_dump(exclude_unset=True)
    if not data:
        raise HTTPException(status_code=400, detail=(
            "Нечего обновлять: передайте хотя бы одно поле модели "
            "(enabled, is_primary, max_cost_usd, price_input_per_1m, "
            "price_output_per_1m, context_window, context_source)."
        ))
    entry = _require_model(ctx, connection_id, model_id)
    # --- validation of ALL fields first (nothing applied yet) ---
    validated: dict = {}
    if "max_cost_usd" in data:
        _validate_limit(data["max_cost_usd"])
        validated["max_cost_usd"] = data["max_cost_usd"]
    if "price_input_per_1m" in data:
        validated["price_input_per_1m"] = _validate_price_422(
            data["price_input_per_1m"], "Цена входных токенов"
        )
    if "price_output_per_1m" in data:
        validated["price_output_per_1m"] = _validate_price_422(
            data["price_output_per_1m"], "Цена выходных токенов"
        )
    if "context_window" in data:
        validated["context_window"] = _validate_context_window_422(
            data["context_window"]
        )
    if "context_source" in data:
        validated["context_source"] = _validate_context_source_422(
            data["context_source"]
        )
    # enabled/is_primary are strictly typed by the pydantic schema; there is
    # nothing else that can fail below.
    # --- apply (only the fields actually sent; everything else untouched) ---
    registry = ctx.model_registry
    if "enabled" in data:
        registry.set_enabled(connection_id, model_id, bool(data["enabled"]))
    if "is_primary" in data:
        if data["is_primary"]:
            registry.set_primary(connection_id, model_id)
        else:
            # Unmark this model only; another primary (if any) is untouched.
            registry.get(connection_id, model_id).is_primary = False
    if "max_cost_usd" in validated:
        # Explicit null removes the limit; an absent key never touches it.
        entry.max_cost_usd = validated["max_cost_usd"]
    # Per-model price/context: assigned directly on THIS model entry (the
    # registry's set_model_metadata treats None as «keep current», which
    # would make an explicit reset to «unknown» impossible). The connection
    # tariff (ConnectionConfig.price_*) and all other models are NOT touched.
    price_touched = (
        "price_input_per_1m" in validated or "price_output_per_1m" in validated
    )
    if "price_input_per_1m" in validated:
        entry.price_input_per_1m = validated["price_input_per_1m"]
    if "price_output_per_1m" in validated:
        entry.price_output_per_1m = validated["price_output_per_1m"]
    if price_touched:
        if entry.price_input_per_1m is None and entry.price_output_per_1m is None:
            # Reset to «unknown»: no stale provenance may survive.
            entry.price_source = None
            entry.price_declared_at = None
        else:
            entry.price_source = "manual"
            entry.price_declared_at = datetime.now(timezone.utc).isoformat()
    if "context_window" in validated:
        entry.context_window = validated["context_window"]
        if entry.context_window is None and "context_source" not in validated:
            # No window → the provenance of a former window is stale.
            entry.context_source = None
        elif entry.context_window is not None and "context_source" not in validated:
            # A manually entered window must not be presented as provider data.
            entry.context_source = "manual"
    if "context_source" in validated:
        entry.context_source = validated["context_source"]
    registry.save()
    return entry.public_dict()


# ---------------------------------------------------------------------------
# DELETE /api/connections/{connection_id}/models/{model_id}
# ---------------------------------------------------------------------------

@models_router.delete("/api/connections/{connection_id}/models/{model_id:path}")
def api_delete_model(connection_id: str, model_id: str, request: Request):
    ctx = _context(request)
    _reject_demo_connection(connection_id)
    _require_connection(ctx, connection_id)
    try:
        ctx.model_registry.remove_model(connection_id, model_id)
    except KeyError:
        raise HTTPException(status_code=404, detail=(
            "Модель не найдена в каталоге этого подключения."
        ))
    ctx.model_registry.save()
    return {"status": "deleted", "connection_id": connection_id, "model_id": model_id}


# ---------------------------------------------------------------------------
# Registration (the coordinator calls this from main.py: 2 lines)
# ---------------------------------------------------------------------------

def register_models_routes(app, context=None) -> None:
    """Mount the models router on the application.

    ``context`` is accepted for the contract signature register(app, context)
    but intentionally unused: every endpoint reads the fresh context from
    ``app.state.context`` per request (the same object either way).
    """
    del context  # endpoints read app.state.context per request
    app.include_router(models_router)


#: Contract alias (.dev_contracts2.md names the registration hook register).
register = register_models_routes
