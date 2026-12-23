"""Local FastAPI application (contract B §4.2 / §4.3).

Security model (LOCAL-ONLY app):

- uvicorn binds to 127.0.0.1 ONLY (see __main__.py; never 0.0.0.0);
- EVERY request — reads (GET, static files) included — must name this
  machine in the ``Host`` header: it is mandatory (HTTP/1.1) and its
  hostname must be exactly ``127.0.0.1`` or ``localhost`` (case-
  insensitive). The port is NOT compared with the configured one (a
  dynamically bound port is valid). This blocks DNS-rebinding style
  READ access from hostile pages (defect fix 2026-12-24: GET used to be
  served to any Host);
- every mutating request (POST/PATCH/PUT/DELETE) must additionally carry
  the header ``X-Studio-Request: 1``; when Origin or Referer is present it
  must point to this very local app (http, host 127.0.0.1/localhost, the
  request's own host:port) — CSRF-style protection for the localhost UI.
  No CORS headers are emitted.
- GET never mutates data; apart from the Host header it needs no special
  headers.
- Errors are short sanitized Russian messages: ``{"detail": "..."}`` — no
  exception internals, no keys, no connection configs (sanitize rules).
- Live provider calls are DISABLED in this build: selecting a real
  connection for a run answers 400 with a Russian explanation; the check and
  models-from-api endpoints are deliberately NOT implemented.

NOTE: no ``from __future__ import annotations`` here on purpose — endpoint
body models are defined inside create_app(), and FastAPI must resolve their
runtime classes (string annotations would degrade them to query params).
"""

import logging
import os
import re
from pathlib import Path
from typing import Any, Callable, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict
from starlette.exceptions import HTTPException as StarletteHTTPException

import gepa_studio
from gepa_studio.connections import ConnectionConfig, ConnectionStore
from gepa_studio.models import ModelRegistry
from gepa_studio.registry import ProviderRegistry
from gepa_studio.secrets import SecretStore, default_secret_store
from gepa_studio.storage import HistoryStore, UnsupportedExportFormat, export_run
from gepa_studio.strategies import STRATEGIES, StrategyLevel
from gepa_studio.task import TaskPreparationService, TaskSpecError
from gepa_studio.task.service import TaskPreparationError
from gepa_studio.task.spec import requirements_signature
from gepa_studio.pricing import CostTracker
from gepa_studio.types import AuthType, BudgetConfig

from .demo import (
    DEMO_EXAMPLES,
    DEMO_MODEL_ID,
    DEMO_ROLE_CONNECTIONS,
    build_demo_providers,
    demo_connection_dicts,
    is_demo_connection_id,
)
from .runs import (
    ActiveRunExistsError,
    RunManager,
)
from .schemas import (
    attach_session,
    classification_from_state_dict,
    connection_to_dict,
    prompt_to_dict,
    run_to_response,
    spec_from_state_dict,
    state_to_dict,
)

__all__ = ["create_app", "AppContext", "STATIC_DIR"]

logger = logging.getLogger("gepa_studio.app")

STATIC_DIR = Path(__file__).resolve().parent / "static"

MUTATING_METHODS = frozenset({"POST", "PATCH", "PUT", "DELETE"})
MODES = ("QUICK", "PRO", "DEEP")
RUN_ROLES = ("task", "reflection", "evaluator")
MAX_RAW_REQUEST_LENGTH = 50_000

#: Host header names allowed for EVERY request (reads included): the local
#: app is bound to 127.0.0.1 only, and a foreign Host (DNS-rebinding style)
#: must never be served. Exact names only, case-insensitive.
ALLOWED_HOST_NAMES = frozenset({"127.0.0.1", "localhost"})

#: Connection PATCH: fields that MAY be explicitly cleared with null —
#: genuinely optional limits/settings (defect fix 2026-12-24: null used to
#: be silently skipped, so a limit could never be removed). auth_header_name
#: is re-validated by ConnectionConfig afterwards (custom_header requires a
#: name).
PATCH_CLEARABLE_FIELDS = frozenset({
    "max_cost_usd", "max_calls", "price_input_per_1m", "price_output_per_1m",
    "temperature", "max_tokens", "context_window", "max_retries",
    "auth_header_name",
})

#: Connection PATCH: mandatory fields — an explicit null is rejected (400).
PATCH_REQUIRED_FIELDS = frozenset({
    "name", "provider", "base_url", "default_model", "auth_type", "enabled",
})

#: Russian field titles for PATCH null-rejection messages.
PATCH_FIELD_TITLES_RU = {
    "name": "название подключения",
    "provider": "провайдер",
    "base_url": "базовый URL",
    "default_model": "модель по умолчанию",
    "auth_type": "тип авторизации",
    "enabled": "признак активности (enabled)",
    "timeout_seconds": "таймаут",
    "safe_headers": "безопасные заголовки (safe_headers)",
}

#: Roles actually used by each mode (contract A): QUICK makes no model calls
#: by default; PRO drives GEPA reflection; DEEP executes and evaluates.
_ROLES_BY_MODE = {
    "QUICK": (),
    "PRO": ("reflection",),
    "DEEP": ("task", "reflection", "evaluator"),
}

_PROVIDER_TITLES_RU = {
    "openai": "OpenAI",
    "deepseek": "DeepSeek",
    "mistral": "Mistral AI",
    "qwen": "Qwen (Alibaba DashScope)",
    "glm": "GLM (Zhipu AI)",
    "kimi": "Kimi (Moonshot)",
    "minimax": "MiniMax",
    "openrouter": "OpenRouter",
    "anthropic": "Anthropic Claude",
    "gemini": "Google Gemini",
    "groq": "Groq",
    "gigachat": "GigaChat (Сбер)",
    "yandexgpt": "YandexGPT (Яндекс)",
}

_STUB_PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>GEPA-Prompt-Studio-RU</title>
</head>
<body>
<h1>GEPA-Prompt-Studio-RU</h1>
<p>Интерфейс ещё не собран: каталог <code>app/static</code> не содержит <code>index.html</code>.</p>
<p>Локальный API доступен на этом же адресе (например, <code>/api/state</code>).</p>
</body>
</html>
"""

_DEFAULT_TOKENS_PER_CALL_ESTIMATE = (1500, 400)  # rough prompt/completion estimate


class AppContext:
    """Everything the endpoints need (stored on app.state.context)."""

    def __init__(
        self,
        *,
        data_dir: Path,
        demo_mode: bool,
        port: int,
        tasks: TaskPreparationService,
        history: HistoryStore,
        connections: ConnectionStore,
        model_registry: ModelRegistry,
        runs: RunManager,
        allow_live: bool = False,
        provider_transport_factory: Optional[Callable[[], Any]] = None,
    ):
        self.data_dir = data_dir
        self.demo_mode = demo_mode
        # Live-call gate: OFF by default; enabling is an explicit owner
        # decision (--enable-live / GEPA_STUDIO_ENABLE_LIVE=1).
        self.allow_live = allow_live
        self.provider_transport_factory = provider_transport_factory
        self.port = port
        self.tasks = tasks
        self.history = history
        self.connections = connections
        self.model_registry = model_registry
        self.runs = runs
        # Seed prompt of the LAST generation per task (this process only;
        # the authoritative copy lives in the history snapshot).
        self.seed_prompts: dict[str, dict] = {}


def default_data_dir() -> Path:
    """Default data dir: <project root>/.gepa_studio (gitignored)."""
    try:
        return Path(__file__).resolve().parents[3] / ".gepa_studio"
    except IndexError:  # pragma: no cover - unusual install layouts
        return Path.cwd() / ".gepa_studio"


def create_app(
    *,
    data_dir: Path | str | None = None,
    demo_mode: bool = False,
    port: int = 8765,
    secret_store: Optional[SecretStore] = None,
    runner_factory: Optional[Callable[..., Any]] = None,
    allow_live: bool | None = None,
    provider_transport_factory: Optional[Callable[[], Any]] = None,
) -> FastAPI:
    """Build the FastAPI application with its AppContext.

    ``allow_live`` gates real provider calls: default OFF; enabling is an
    explicit owner decision (--enable-live / GEPA_STUDIO_ENABLE_LIVE=1).
    Adding an API key never enables spending by itself.
    ``provider_transport_factory`` builds test transports (MockTransport)
    for the prepared cloud path.
    """
    resolved_dir = Path(data_dir) if data_dir is not None else default_data_dir()
    resolved_dir.mkdir(parents=True, exist_ok=True)
    history = HistoryStore(resolved_dir / "studio.db")
    connections = ConnectionStore(
        root=resolved_dir.parent,
        secret_store=secret_store or default_secret_store(resolved_dir),
        # Isolation (defect fix 2026-12-24): the connections/secrets dir is
        # THIS app's data_dir — never the shared <parent>/.gepa_studio,
        # which two apps with sibling data dirs would have collided in.
        directory=resolved_dir,
    )
    model_registry = ModelRegistry(storage_path=resolved_dir / "models.json")
    tasks_service = TaskPreparationService()
    run_manager = RunManager(
        history=history,
        work_dir=resolved_dir / "runs",
        runner_factory=runner_factory,
    )
    context = AppContext(
        data_dir=resolved_dir,
        demo_mode=demo_mode,
        port=port,
        tasks=tasks_service,
        history=history,
        connections=connections,
        model_registry=model_registry,
        runs=run_manager,
        allow_live=allow_live,
        provider_transport_factory=provider_transport_factory,
    )

    app = FastAPI(
        title="GEPA-Prompt-Studio-RU",
        version=gepa_studio.__version__,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.context = context

    # Manual model management routes (stabilization block): implemented in
    # models_api.py against the existing ModelRegistry; registered after the
    # context is set so endpoints always see it. (Coordinator integration.)
    from .chains_api import register as register_chains_routes
    from .models_api import register_models_routes
    from .sessions_api import register as register_sessions_routes

    register_models_routes(app)
    register_sessions_routes(app)
    register_chains_routes(app)
    # Launch routes (bindings: available choices + plan preview) — read-only
    # endpoints on top of the current app state; the run creation keeps its
    # own endpoint below.
    from .bindings import register_launch_routes

    register_launch_routes(app)

    # ------------------------------------------------------------------
    # Local CSRF protection: origin check + X-Studio-Request header
    # ------------------------------------------------------------------

    @app.middleware("http")
    async def local_csrf_guard(request: Request, call_next):
        # Host check for EVERY request (defect fix 2026-12-24): reads used to
        # be served to any Host, which allowed DNS-rebinding style reading of
        # local studio data from hostile pages. Host is mandatory (HTTP/1.1)
        # and its hostname must be THIS machine's loopback.
        host_header = request.headers.get("host", "")
        if not _host_allowed(host_header):
            return JSONResponse(status_code=403, content={"detail": (
                "Запрос отклонён: недопустимый адрес (Host). "
                "Разрешены только 127.0.0.1 и localhost."
            )})
        if request.method in MUTATING_METHODS:
            # The authoritative comparison target is the request's own Host
            # header (the actual host:port the client used), NOT the
            # configured port: with a dynamically bound port (or a launcher
            # override) they can differ, and a valid same-origin request
            # would be wrongly rejected.
            origin = request.headers.get("origin")
            referer = request.headers.get("referer")
            if origin is not None and not _same_origin(origin, host_header):
                return JSONResponse(status_code=403, content={"detail": (
                    "Запрос отклонён: недопустимый источник (Origin). "
                    "Разрешены только 127.0.0.1 и localhost на порту этого приложения."
                )})
            if referer is not None and not _same_origin(referer, host_header):
                return JSONResponse(status_code=403, content={"detail": (
                    "Запрос отклонён: недопустимый источник (Referer). "
                    "Разрешены только 127.0.0.1 и localhost на порту этого приложения."
                )})
            if request.headers.get("x-studio-request") != "1":
                return JSONResponse(status_code=403, content={"detail": (
                    "Запрос отклонён: отсутствует обязательный заголовок "
                    "X-Studio-Request: 1."
                )})
        return await call_next(request)

    @app.exception_handler(RequestValidationError)
    async def validation_error_handler(request: Request, exc: RequestValidationError):
        return JSONResponse(status_code=400, content={"detail": (
            "Некорректный формат запроса: проверьте передаваемые данные."
        )})

    @app.exception_handler(StarletteHTTPException)
    async def http_error_handler(request: Request, exc: StarletteHTTPException):
        detail = exc.detail if isinstance(exc.detail, str) else (
            "Ошибка запроса."
        )
        return JSONResponse(status_code=exc.status_code, content={"detail": detail})

    @app.exception_handler(Exception)
    async def unhandled_error_handler(request: Request, exc: Exception):
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": (
            "Внутренняя ошибка приложения. Подробности в журнале сервера."
        )})

    # ------------------------------------------------------------------
    # State / examples / static
    # ------------------------------------------------------------------

    @app.get("/api/state")
    def api_state(request: Request):
        ctx: AppContext = request.app.state.context
        return {
            "app": "GEPA-Prompt-Studio-RU",
            "version": gepa_studio.__version__,
            "demo_mode": ctx.demo_mode,
            # Honest gate state: live calls are forbidden by default; enabling
        # is an explicit owner decision (--enable-live or GEPA_STUDIO_ENABLE_LIVE=1);
        # adding an API key never enables spending by itself.
        "live_calls_enabled": bool(ctx.allow_live),
            "active_run": ctx.runs.active_run(),
        }

    @app.get("/api/examples")
    def api_examples(request: Request):
        return {"examples": [dict(example) for example in DEMO_EXAMPLES]}

    @app.get("/", include_in_schema=False)
    def root():
        index = STATIC_DIR / "index.html"
        if index.is_file():
            return FileResponse(index, media_type="text/html; charset=utf-8")
        return HTMLResponse(_STUB_PAGE, status_code=200)

    _STATIC_MEDIA = {
        "css": "text/css; charset=utf-8",
        "js": "text/javascript; charset=utf-8",
        "mjs": "text/javascript; charset=utf-8",
        "html": "text/html; charset=utf-8",
        "svg": "image/svg+xml",
        "png": "image/png",
        "jpg": "image/jpeg",
        "ico": "image/x-icon",
        "json": "application/json; charset=utf-8",
        "woff2": "font/woff2",
    }

    def _serve_static(filename: str):
        # Simple names only: no separators, no traversal.
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,120}", filename) or ".." in filename:
            raise HTTPException(status_code=404, detail="Файл не найден.")
        path = STATIC_DIR / filename
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Файл не найден.")
        media = _STATIC_MEDIA.get(path.suffix.lstrip(".").lower(), "application/octet-stream")
        return FileResponse(path, media_type=media)

    @app.get("/static/{filename}", include_in_schema=False)
    def static_prefixed(filename: str):
        return _serve_static(filename)

    @app.get("/{filename}", include_in_schema=False)
    def static_root_level(filename: str):
        # Fallback for flat references like "app.js" from index.html.
        suffix = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        if suffix in _STATIC_MEDIA or filename == "favicon.ico":
            return _serve_static(filename)
        raise HTTPException(status_code=404, detail="Страница не найдена.")

    # ------------------------------------------------------------------
    # Tasks
    # ------------------------------------------------------------------

    class TaskCreateBody(BaseModel):
        raw_request: str
        analysis_kind: str = "rule"

    @app.post("/api/tasks")
    def api_create_task(body: TaskCreateBody, request: Request):
        ctx: AppContext = request.app.state.context
        if body.analysis_kind != "rule":
            raise HTTPException(status_code=400, detail=(
                "В этой сборке доступен только rule-анализ (без облачных вызовов)."
            ))
        if not body.raw_request.strip():
            raise HTTPException(status_code=400, detail=(
                "Опишите задачу: запрос не должен быть пустым."
            ))
        if len(body.raw_request) > MAX_RAW_REQUEST_LENGTH:
            raise HTTPException(status_code=400, detail=(
                "Запрос слишком длинный: максимум 50 000 символов."
            ))
        try:
            state = ctx.tasks.submit(body.raw_request)
        except TaskSpecError:
            raise HTTPException(status_code=400, detail=(
                "Не удалось начать подготовку задачи: проверьте текст запроса."
            ))
        payload = state_to_dict(state)
        payload["from_history"] = False
        payload["seed_prompt"] = ctx.seed_prompts.get(state.task_id)
        attach_session(payload, ctx.tasks, state.task_id)
        ctx.history.save_task_snapshot(payload)
        return payload

    @app.get("/api/tasks")
    def api_list_tasks(request: Request):
        ctx: AppContext = request.app.state.context
        items = ctx.history.list_tasks()
        return {"tasks": [
            {
                "task_id": item["task_id"],
                "created_at": item["created_at"],
                "updated_at": item["updated_at"],
                "status": item["status"],
                "request_preview": item["request_preview"],
            }
            for item in items
        ]}

    def _ensure_live_state(ctx: AppContext, task_id: str):
        """Return (state, session_error): restore session from history if needed."""
        try:
            return ctx.tasks.get(task_id), None
        except KeyError:
            pass
        row = ctx.history.get_task(task_id)
        if row is None:
            return None, None
        session = (row.get("state") or {}).get("session")
        if not session:
            return None, None
        try:
            ctx.tasks.restore_session(session, task_id=task_id)
        except TaskPreparationError as exc:
            return None, f"Снимок сессии повреждён, продолжение недоступно: {exc}"
        return ctx.tasks.get(task_id), None

    def _live_state(ctx: AppContext, task_id: str):
        try:
            return ctx.tasks.get(task_id)
        except KeyError:
            return None

    def _state_payload_from_history(ctx: AppContext, task_id: str) -> Optional[dict]:
        row = ctx.history.get_task(task_id)
        if row is None:
            return None
        stored = dict(row.get("state") or {})
        if not stored:
            return None
        stored.setdefault("task_id", task_id)
        stored.setdefault("status", row["status"])
        stored["questions"] = []
        stored["from_history"] = True
        stored.setdefault("seed_prompt", None)
        return stored

    @app.get("/api/tasks/{task_id}")
    def api_get_task(task_id: str, request: Request):
        ctx: AppContext = request.app.state.context
        state, session_error = _ensure_live_state(ctx, task_id)
        if state is not None:
            payload = state_to_dict(state)
            payload["from_history"] = False
            payload["seed_prompt"] = ctx.seed_prompts.get(task_id)
            attach_session(payload, ctx.tasks, task_id)
            ctx.history.save_task_snapshot(payload)
            return payload
        stored = _state_payload_from_history(ctx, task_id)
        if stored is None:
            raise HTTPException(status_code=404, detail="Задача не найдена.")
        if session_error:
            stored["session_error"] = session_error
        return stored

    class AnswersBody(BaseModel):
        answers: dict[str, Optional[str]]

    @app.post("/api/tasks/{task_id}/answers")
    def api_answer_task(task_id: str, body: AnswersBody, request: Request):
        ctx: AppContext = request.app.state.context
        _restored_state, session_error = _ensure_live_state(ctx, task_id)
        if session_error:
            raise HTTPException(status_code=409, detail=session_error)
        try:
            state = ctx.tasks.answer(task_id, body.answers)
        except KeyError:
            raise HTTPException(status_code=404, detail=(
                "Задача не найдена или недоступна для ответов после "
                "перезапуска приложения."
            ))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_ru_answers_error(str(exc)))
        payload = state_to_dict(state)
        payload["from_history"] = False
        payload["seed_prompt"] = ctx.seed_prompts.get(task_id)
        attach_session(payload, ctx.tasks, task_id)
        ctx.history.save_task_snapshot(payload)
        return payload

    class PromptBody(BaseModel):
        generator: str = "template"
        allow_not_ready: bool = False

    @app.post("/api/tasks/{task_id}/prompt")
    def api_task_prompt(task_id: str, body: PromptBody, request: Request):
        ctx: AppContext = request.app.state.context
        try:
            state = ctx.tasks.get(task_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=(
                "Задача не найдена или недоступна после перезапуска приложения."
            ))
        if body.generator == "provider":
            raise HTTPException(status_code=501, detail=(
                "Генерация промпта моделью недоступна: живые вызовы отключены "
                "до отдельного решения владельца."
            ))
        if body.generator != "template":
            raise HTTPException(status_code=400, detail=(
                "Неизвестный генератор: доступен template."
            ))
        if not state.ready and not body.allow_not_ready:
            raise HTTPException(status_code=400, detail=(
                "Задача не готова к генерации промпта. "
                + (state.status_note or "Ответьте на обязательные вопросы.")
            ))
        prompt_payload = _generate_template_prompt(state, body.allow_not_ready)
        # A generated prompt becomes an immutable version (source=template);
        # runs reference versions instead of loose text.
        _version = ctx.history.save_prompt_version(
            task_id,
            prompt_payload.get("prompt_text", ""),
            source="template",
            note="Сгенерирован шаблонным генератором",
            task_signature=requirements_signature(state.spec),
        )
        prompt_payload = dict(prompt_payload)
        prompt_payload["version_id"] = _version["version_id"]
        prompt_payload["version_number"] = _version["version_number"]
        ctx.seed_prompts[task_id] = prompt_payload
        payload = state_to_dict(state)
        payload["from_history"] = False
        payload["seed_prompt"] = prompt_payload
        attach_session(payload, ctx.tasks, task_id)
        ctx.history.save_task_snapshot(payload)
        return prompt_payload

    # ------------------------------------------------------------------
    # Budget preview
    # ------------------------------------------------------------------

    @app.get("/api/budget-preview")
    def api_budget_preview(request: Request, task_id: str = "", mode: str = "PRO"):
        ctx: AppContext = request.app.state.context
        if mode not in MODES:
            raise HTTPException(status_code=400, detail=(
                "Неизвестный режим: доступен QUICK, PRO или DEEP."
            ))
        if not task_id:
            raise HTTPException(status_code=400, detail=(
                "Укажите задачу: параметр task_id обязателен."
            ))
        state = _live_state(ctx, task_id)
        if state is not None:
            state_dict = state_to_dict(state)
        else:
            state_dict = _state_payload_from_history(ctx, task_id)
        if state_dict is None:
            raise HTTPException(status_code=404, detail="Задача не найдена.")
        if state_dict.get("status") != "ready":
            raise HTTPException(status_code=400, detail=(
                "Задача не готова: предпросмотр бюджета недоступен. "
                + str(state_dict.get("status_note") or "")
            ))
        selectors = {role: None for role in _ROLES_BY_MODE[mode]}
        planned = _plan_run(ctx, selectors)
        estimate = _planned_estimate(planned)
        return {
            "planned": planned,
            "limits": _mode_limits(mode),
            "estimate_usd": estimate,
            "note": _budget_note(mode, ctx.demo_mode),
        }

    # ------------------------------------------------------------------
    # Runs
    # ------------------------------------------------------------------

    class BudgetBody(BaseModel):
        max_cost_usd: Optional[float] = None
        max_calls: Optional[int] = None
        max_metric_calls: Optional[int] = None

    class RunCreateBody(BaseModel):
        task_id: str
        mode: str
        providers: dict[str, str] = {}
        budget: Optional[BudgetBody] = None
        confirm_paid: bool = False
        # Optional extension (documented in the workstream report): explicit
        # seed prompt overrides the stored one; the canonical UI flow always
        # generates the prompt first and relies on the stored copy.
        seed_prompt_text: Optional[str] = None

    @app.post("/api/runs")
    def api_create_run(body: RunCreateBody, request: Request):
        ctx: AppContext = request.app.state.context
        if body.mode not in MODES:
            raise HTTPException(status_code=400, detail=(
                "Неизвестный режим: доступен QUICK, PRO или DEEP."
            ))
        state = _live_state(ctx, body.task_id)
        if state is not None:
            state_dict = state_to_dict(state)
        else:
            state_dict = _state_payload_from_history(ctx, body.task_id)
        if state_dict is None:
            raise HTTPException(status_code=404, detail="Задача не найдена.")
        if state_dict.get("status") != "ready":
            raise HTTPException(status_code=400, detail=(
                "Задача не готова к запуску эксперимента. "
                + str(state_dict.get("status_note") or "")
            ))
        seed = (body.seed_prompt_text or "").strip()
        if not seed:
            # Last generation in this process...
            seed = str((ctx.seed_prompts.get(body.task_id) or {}).get(
                "prompt_text", ""
            ) or "").strip()
        if not seed:
            # ...or the seed stored with the task snapshot (survives restarts).
            row = ctx.history.get_task(body.task_id)
            stored_state = (row or {}).get("state") or {}
            seed = str((stored_state.get("seed_prompt") or {}).get(
                "prompt_text", ""
            ) or "").strip()
        if not seed:
            raise HTTPException(status_code=400, detail=(
                "Сначала сгенерируйте промпт для задачи (раздел "
                "«Промпт и эксперимент»)."
            ))
        selectors = _validate_provider_selectors(ctx, body.providers)
        planned = _plan_run(ctx, selectors)
        if _needs_payment_confirmation(planned) and not body.confirm_paid:
            return JSONResponse(status_code=403, content={
                "detail": (
                    "Запуск затрагивает платные модели или модели с неизвестной "
                    "ценой. Подтвердите запуск (confirm_paid=true) или выберите "
                    "демо-провайдеры."
                ),
                "planned": planned,
            })
        budget_kwargs = _validate_budget(body.budget)
        if body.budget is None and ctx.demo_mode:
            # Generous demo default (coordinator note): the run tracker still
            # meters everything; demo calls are free anyway.
            budget_kwargs.setdefault("max_calls", 200)
        budget = BudgetConfig(**budget_kwargs)
        max_metric_calls = body.budget.max_metric_calls if body.budget else None
        if max_metric_calls is not None and max_metric_calls < 1:
            raise HTTPException(status_code=400, detail=(
                "max_metric_calls должен быть целым числом не меньше 1."
            ))
        spec = spec_from_state_dict(state_dict)
        classification = classification_from_state_dict(state_dict)
        if classification is None:
            raise HTTPException(status_code=400, detail=(
                "У задачи нет классификации: запуск невозможен."
            ))
        params = {
            "mode": body.mode,
            "providers": selectors,
            "budget": budget_kwargs,
            "max_metric_calls": max_metric_calls,
            "confirm_paid": body.confirm_paid,
            "demo": ctx.demo_mode,
        }
        try:
            run_id = ctx.runs.start(
                task_id=body.task_id, mode=body.mode, demo=ctx.demo_mode,
                seed_prompt_text=seed, spec=spec, classification=classification,
                providers_factory=_make_providers_factory(ctx),
                budget=budget, max_metric_calls=max_metric_calls, params=params,
            )
        except ActiveRunExistsError:
            return JSONResponse(status_code=409, content={"detail": (
                "Уже выполняется другой эксперимент: одновременно возможен "
                "только один запуск. Дождитесь завершения или остановите "
                "текущий запуск."
            )})
        return JSONResponse(status_code=202, content={"run_id": run_id})

    @app.get("/api/runs/{run_id}")
    def api_get_run(run_id: str, request: Request):
        ctx: AppContext = request.app.state.context
        run = ctx.history.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Запуск не найден.")
        return run_to_response(run)

    @app.post("/api/runs/{run_id}/stop")
    def api_stop_run(run_id: str, request: Request):
        ctx: AppContext = request.app.state.context
        outcome = ctx.runs.stop(run_id)
        if outcome is None:
            raise HTTPException(status_code=404, detail="Запуск не найден.")
        # Honest idempotency (review finding #3): an active run is stopped
        # (true, repeatedly); a run that already finished cannot be stopped
        # — say so explicitly instead of claiming success.
        return {"stopped": bool(outcome), "already_finished": not outcome}

    @app.get("/api/runs")
    def api_list_runs(request: Request, task_id: Optional[str] = None):
        ctx: AppContext = request.app.state.context
        runs = ctx.history.list_runs(task_id=task_id or None)
        return {"runs": [
            {
                "run_id": run["run_id"],
                "task_id": run["task_id"],
                "mode": run["mode"],
                "status": run["status"],
                "demo": run["demo"],
                "created_at": run["created_at"],
                "finished_at": run["finished_at"],
            }
            for run in runs
        ]}

    @app.get("/api/runs/{run_id}/export")
    def api_export_run(run_id: str, request: Request, format: str = "md"):
        ctx: AppContext = request.app.state.context
        run = ctx.history.get_run(run_id)
        if run is None:
            raise HTTPException(status_code=404, detail="Запуск не найден.")
        try:
            text = export_run(run, format)
        except UnsupportedExportFormat:
            raise HTTPException(status_code=400, detail=(
                "Неизвестный формат экспорта: доступен md, json или txt."
            ))
        media = {
            "md": "text/markdown; charset=utf-8",
            "json": "application/json; charset=utf-8",
            "txt": "text/plain; charset=utf-8",
        }[format]
        return Response(
            content=text,
            media_type=media,
            headers={
                "Content-Disposition": f'attachment; filename="run-{run_id}.{format}"'
            },
        )

    # ------------------------------------------------------------------
    # Providers / connections / models
    # ------------------------------------------------------------------

    @app.get("/api/providers")
    def api_providers(request: Request):
        registry = ProviderRegistry()  # honest env-based statuses
        items = []
        for name, spec in sorted(registry.all_specs().items()):
            items.append({
                "name": name,
                "title": _PROVIDER_TITLES_RU.get(name, name),
                "status": registry.status_of(name).value,
                "notes": _provider_notes_ru(spec),
            })
        return {"providers": items}

    @app.get("/api/connections")
    def api_connections(request: Request):
        ctx: AppContext = request.app.state.context
        items: list[dict] = []
        # Both kinds are shown, each honestly labeled (review finding #4):
        # real user connections stay visible in demo mode too — a connection
        # the user created must not silently disappear from the list; demo
        # connections carry demo=true and exist only in demo mode.
        if not ctx.demo_mode:
            for info in ctx.connections.list():
                items.append(_connection_item(ctx, info.id))
        else:
            for info in ctx.connections.list():
                items.append(_connection_item(ctx, info.id))
            items.extend(demo_connection_dicts())
        return {"connections": items}

    class ConnectionBody(BaseModel):
        # Unknown fields are REJECTED (defect fix 2026-12-24: they used to be
        # silently ignored, hiding typos from the user). Pydantic's 422 is
        # translated into 400 with a Russian message by the handler below.
        model_config = ConfigDict(extra="forbid")

        name: str
        provider: str = "custom"
        base_url: str = ""
        default_model: str = ""
        auth_type: str = "bearer"
        auth_header_name: Optional[str] = None
        api_key: Optional[str] = None
        secret_headers: Optional[dict[str, str]] = None
        safe_headers: Optional[dict[str, str]] = None
        max_cost_usd: Optional[float] = None
        max_calls: Optional[int] = None
        price_input_per_1m: Optional[float] = None
        price_output_per_1m: Optional[float] = None
        temperature: Optional[float] = None
        max_tokens: Optional[int] = None
        timeout_seconds: Optional[float] = None
        max_retries: Optional[int] = None
        context_window: Optional[int] = None
        enabled: bool = True

    @app.post("/api/connections", status_code=201)
    def api_create_connection(body: ConnectionBody, request: Request):
        ctx: AppContext = request.app.state.context
        # Same rule as POST /key (review F5, 2026-12-24): a blank or
        # whitespace-only key is a mistake — reject it instead of storing
        # junk and reporting has_api_key=true.
        api_key = (body.api_key or "").strip()
        if body.api_key is not None and not api_key:
            raise HTTPException(status_code=400, detail=(
                "Ключ не может быть пустым."
            ))
        cfg = _connection_config_from_body(body)
        try:
            created = ctx.connections.create(
                cfg,
                api_key=(api_key or None),
                secret_header_values=(body.secret_headers or None),
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_ru_connection_error(str(exc)))
        except Exception:
            logger.exception("connection create failed")
            raise HTTPException(status_code=500, detail=(
                "Не удалось сохранить подключение. Подробности в журнале сервера."
            ))
        return _connection_item(ctx, created.id)

    class ConnectionPatchBody(BaseModel):
        # Unknown fields are REJECTED (same as ConnectionBody).
        model_config = ConfigDict(extra="forbid")

        name: Optional[str] = None
        provider: Optional[str] = None
        base_url: Optional[str] = None
        default_model: Optional[str] = None
        auth_type: Optional[str] = None
        auth_header_name: Optional[str] = None
        safe_headers: Optional[dict[str, str]] = None
        max_cost_usd: Optional[float] = None
        max_calls: Optional[int] = None
        price_input_per_1m: Optional[float] = None
        price_output_per_1m: Optional[float] = None
        temperature: Optional[float] = None
        max_tokens: Optional[int] = None
        timeout_seconds: Optional[float] = None
        max_retries: Optional[int] = None
        context_window: Optional[int] = None
        enabled: Optional[bool] = None

    @app.patch("/api/connections/{connection_id}")
    def api_patch_connection(connection_id: str, body: ConnectionPatchBody, request: Request):
        ctx: AppContext = request.app.state.context
        _reject_demo_connection(ctx, connection_id)
        data = body.model_dump(exclude_unset=True)
        fields: dict[str, Any] = {}
        for key, value in data.items():
            if value is None:
                # Explicit null vs absent field (defect fix 2026-12-24: null
                # used to be silently skipped, so an optional limit could
                # never be cleared). Null is allowed ONLY for genuinely
                # optional fields; mandatory fields answer 400.
                if key in PATCH_REQUIRED_FIELDS:
                    raise HTTPException(status_code=400, detail=(
                        f"Поле «{PATCH_FIELD_TITLES_RU[key]}» обязательно и "
                        "не может быть передано как null."
                    ))
                if key not in PATCH_CLEARABLE_FIELDS:
                    raise HTTPException(status_code=400, detail=(
                        f"Поле «{PATCH_FIELD_TITLES_RU.get(key, key)}» не "
                        "может быть сброшено значением null."
                    ))
                fields[key] = value
            elif key == "auth_type":
                fields["auth_type"] = _parse_auth_type(value)
            elif key == "safe_headers":
                fields["extra_headers"] = dict(value)
                fields["safe_header_names"] = list(value.keys())
            else:
                fields[key] = value
        if not fields:
            raise HTTPException(status_code=400, detail=(
                "Нечего обновлять: передайте хотя бы одно поле подключения."
            ))
        try:
            ctx.connections.update(connection_id, **fields)
        except KeyError:
            raise HTTPException(status_code=404, detail="Подключение не найдено.")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_ru_connection_error(str(exc)))
        return _connection_item(ctx, connection_id)

    class KeyBody(BaseModel):
        api_key: str

    @app.post("/api/connections/{connection_id}/key")
    def api_set_key(connection_id: str, body: KeyBody, request: Request):
        ctx: AppContext = request.app.state.context
        _reject_demo_connection(ctx, connection_id)
        key = body.api_key.strip()
        if not key:
            raise HTTPException(status_code=400, detail=(
                "Ключ не может быть пустым."
            ))
        try:
            ctx.connections.set_api_key(connection_id, key)
        except KeyError:
            raise HTTPException(status_code=404, detail="Подключение не найдено.")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_ru_connection_error(str(exc)))
        return {
            "status": "ok",
            "has_api_key": True,
            "api_key_mask": _mask_of(key),
        }

    @app.delete("/api/connections/{connection_id}")
    def api_delete_connection(connection_id: str, request: Request):
        ctx: AppContext = request.app.state.context
        _reject_demo_connection(ctx, connection_id)
        try:
            ctx.connections.delete(connection_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="Подключение не найдено.")
        except Exception:
            logger.exception("connection delete failed")
            raise HTTPException(status_code=500, detail=(
                "Не удалось удалить подключение. Подробности в журнале сервера."
            ))
        return {"status": "deleted", "id": connection_id}

    @app.get("/api/models")
    def api_models(request: Request, connection_id: Optional[str] = None):
        ctx: AppContext = request.app.state.context
        if connection_id:
            if is_demo_connection_id(connection_id):
                if not ctx.demo_mode:
                    raise HTTPException(status_code=404, detail="Подключение не найдено.")
                return {
                    "connection_id": connection_id,
                    "models": [{
                        "connection_id": connection_id,
                        "model_id": DEMO_MODEL_ID,
                        "enabled": True,
                        "is_primary": True,
                        "is_fallback": False,
                        "roles": [],
                        "availability": "unknown",
                        "added_manually": True,
                        "max_cost_usd": None,
                        "last_checked_at": None,
                    }],
                }
            try:
                ctx.connections.get(connection_id)
            except KeyError:
                raise HTTPException(status_code=404, detail="Подключение не найдено.")
            entries = ctx.model_registry.list_models(connection_id)
            return {
                "connection_id": connection_id,
                "models": [entry.public_dict() for entry in entries],
            }
        return {
            "models": [
                entry.public_dict() for entry in ctx.model_registry.list_models()
            ]
        }

    return app


# ---------------------------------------------------------------------------
# Helpers (module level so they are unit-testable)
# ---------------------------------------------------------------------------

def _same_origin(value: str, host_header: str) -> bool:
    """Origin/Referer must be THIS local app.

    Compared against the request's own ``Host`` header: http scheme, host
    127.0.0.1/localhost, and the SAME host:port the request was sent to.
    This is authoritative for any bound port (static or dynamic).
    """
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return False
    if parts.scheme != "http":
        return False
    host = (parts.hostname or "").lower()
    if host not in ("127.0.0.1", "localhost"):
        return False
    try:
        target = urlsplit(f"http://{host_header.strip()}")
    except ValueError:
        return False
    target_host = (target.hostname or "").lower()
    # Both sides must be THIS machine's loopback names; cross-use of
    # 127.0.0.1/localhost on the same port is the same trust domain, so it
    # is allowed, but any other host name (or a different port) is not.
    if target_host not in ("127.0.0.1", "localhost"):
        return False
    # Port access RAISES ValueError for a malformed port (e.g. a crafted
    # Origin "http://127.0.0.1:8765.evil.com"); such a source is simply not
    # ours — reject instead of crashing (review F2, 2026-12-24).
    try:
        origin_port = parts.port
        target_port = target.port
    except ValueError:
        return False
    return origin_port == target_port


def _host_allowed(host_header: str) -> bool:
    """HTTP/1.1 Host header must name THIS machine's loopback.

    Host is mandatory (HTTP/1.1): an empty or missing header is rejected.
    The hostname must be exactly 127.0.0.1 or localhost (case-insensitive);
    the port is NOT compared with the configured port (a dynamically bound
    port is valid). Host is checked for every request; it is NOT trusted as
    the sole truth for anything else (Origin/Referer keep their own checks).
    """
    text = (host_header or "").strip()
    if not text:
        return False
    # Malformed Host headers are rejected BEFORE any (lenient) URL parsing
    # (review F3, 2026-12-24): strip()/urlsplit() would otherwise silently
    # normalize away whitespace and userinfo ('@') and accept them. A real
    # browser never sends a Host containing whitespace, '@' or non-ASCII.
    raw = host_header or ""
    if any(ch.isspace() for ch in raw) or "@" in raw or not raw.isascii():
        return False
    try:
        parsed = urlsplit(f"http://{text}")
        parsed.port  # a malformed port must not slip through
    except ValueError:
        return False
    host = (parsed.hostname or "").lower()
    return host in ALLOWED_HOST_NAMES


def _ru_answers_error(message: str) -> str:
    """Translate service validation failures into short Russian messages."""
    if "is not currently open" in message:
        return ("Этот вопрос сейчас не открыт для ответа: возможно, он уже "
                "был отвечен или ещё не задан.")
    if "is already answered" in message:
        return "На этот вопрос уже был дан ответ."
    if "Invalid answer for" in message:
        return "Некорректный ответ: ожидается непустой текст."
    if "Category answer must be" in message:
        return "Ответ по категории должен быть непустой строкой."
    if "Category is not among" in message:
        return "Выбранная категория не входит в предложенные варианты."
    if "answers must be a dict" in message:
        return "Некорректный формат ответов: ожидается объект «вопрос — ответ»."
    return "Ответ не принят: проверьте правильность заполнения формы."


def _ru_connection_error(message: str) -> str:
    """Short Russian messages for connection validation failures."""
    checks = (
        ("name is empty", "Название подключения не может быть пустым."),
        ("base_url is empty", "Базовый URL подключения не может быть пустым."),
        ("auth_header_name required", (
            "Для типа авторизации custom_header нужно имя заголовка."
        )),
        ("temperature out of range", "Температура должна быть в диапазоне от 0 до 2."),
        ("max_tokens must be positive", "Лимит токенов ответа должен быть положительным."),
        ("context_window must be positive", "Размер окна контекста должен быть положительным."),
        ("timeout_seconds must be positive", "Таймаут должен быть положительным числом."),
        ("max_retries must be", "Число повторов не может быть отрицательным."),
        ("is secret by name", "Этот заголовок секретный: сохраните его через поле secret_headers."),
        ("is not explicitly marked safe", (
            "Заголовок не помечен как безопасный: добавьте его в safe_headers "
            "или передайте как секретный."
        )),
        ("appears in both extra and secret", "Заголовок не может быть одновременно безопасным и секретным."),
        ("must be a finite number >= 0", "Цены и лимиты должны быть конечными числами не меньше нуля."),
        ("max_cost_usd must be >= 0", "Лимит стоимости не может быть отрицательным."),
        ("already exists", "Подключение с таким идентификатором уже существует."),
        ("Unknown fields", "Обнаружены неизвестные поля подключения."),
    )
    for fragment, russian in checks:
        if fragment in message:
            return russian
    return "Некорректные данные подключения: проверьте заполнение полей."


def _parse_auth_type(value: str) -> AuthType:
    try:
        return AuthType(value)
    except ValueError:
        raise HTTPException(status_code=400, detail=(
            "Неизвестный тип авторизации: доступны bearer, x_api_key, "
            "custom_header, none."
        ))


def _mask_of(key: str) -> str:
    # Show a tail ONLY for long enough values: for a 4-char key the old
    # mask ("••••" + last 4) revealed the WHOLE secret (review finding #2).
    if len(key) >= 8:
        return "••••" + key[-4:]
    return "••••"


def _reject_demo_connection(ctx: AppContext, connection_id: str) -> None:
    if is_demo_connection_id(connection_id):
        raise HTTPException(status_code=400, detail=(
            "Демо-подключение доступно только для просмотра: изменить или "
            "удалить его нельзя."
        ))


def _connection_item(ctx: AppContext, connection_id: str) -> dict:
    cfg = ctx.connections.get(connection_id)
    key = ctx.connections.get_api_key(connection_id)
    item = connection_to_dict(
        cfg,
        has_api_key=key is not None,
        api_key_mask=_mask_of(key) if key else None,
        models_count=len(ctx.model_registry.list_models(connection_id)),
        demo=False,
    )
    # The custom-header NAME is part of the public config (its VALUE lives in
    # the SecretStore); the UI needs it to edit custom_header auth
    # (defect fix 2026-12-24).
    item["auth_header_name"] = cfg.auth_header_name
    return item


def _connection_config_from_body(body) -> ConnectionConfig:
    cfg = ConnectionConfig(
        id="",
        name=body.name.strip(),
        provider=(body.provider or "custom").strip() or "custom",
        base_url=body.base_url.strip(),
        default_model=body.default_model.strip(),
        auth_type=_parse_auth_type(body.auth_type),
        auth_header_name=(body.auth_header_name or "").strip() or None,
        max_cost_usd=body.max_cost_usd,
        max_calls=body.max_calls,
        price_input_per_1m=body.price_input_per_1m,
        price_output_per_1m=body.price_output_per_1m,
        temperature=body.temperature,
        max_tokens=body.max_tokens,
        timeout_seconds=body.timeout_seconds if body.timeout_seconds else 60.0,
        max_retries=body.max_retries if body.max_retries is not None else 3,
        context_window=body.context_window,
        enabled=body.enabled,
    )
    if body.safe_headers:
        cfg.extra_headers = dict(body.safe_headers)
        cfg.safe_header_names = list(body.safe_headers.keys())
    return cfg


def _provider_notes_ru(spec) -> str:
    if getattr(spec, "protocol", "") == "custom_required":
        return (
            "Проприетарный протокол: свой адаптер не реализован, статус не "
            "выше «NOT CONFIGURED». Живые проверки отключены в этой сборке."
        )
    return (
        "OpenAI-совместимый протокол. Ключ хранится в подключениях через "
        "SecretStore. «CONFIGURED» означает только наличие ключа, а не "
        "проверенный вызов; живые проверки отключены в этой сборке."
    )


def _validate_provider_selectors(ctx: AppContext, providers: dict[str, str]) -> dict[str, str]:
    """Validate role -> selector mapping; live calls stay disabled."""
    unknown_roles = set(providers) - set(RUN_ROLES)
    if unknown_roles:
        raise HTTPException(status_code=400, detail=(
            "Неизвестные роли провайдеров: " + ", ".join(sorted(unknown_roles))
            + ". Доступны: task, reflection, evaluator."
        ))
    selectors = dict(providers)
    if not selectors:
        if ctx.demo_mode:
            return {role: "demo" for role in RUN_ROLES}
        raise HTTPException(status_code=400, detail=(
            "Не выбраны провайдеры для запуска. Вне деморежима нужны реальные "
            "подключения для ролей task, reflection, evaluator — но живые "
            "вызовы отключены в этой сборке до отдельного решения владельца. "
            "Запустите приложение с --demo для демо-провайдеров."
        ))
    for role, selector in selectors.items():
        if selector == "demo" or is_demo_connection_id(selector):
            if not ctx.demo_mode:
                raise HTTPException(status_code=400, detail=(
                    "Демо-провайдеры доступны только в деморежиме (запуск "
                    "приложения с --demo)."
                ))
            continue
        try:
            ctx.connections.get(selector)
        except KeyError:
            raise HTTPException(status_code=400, detail=(
                "Подключение не найдено: выберите существующее подключение "
                "или «demo» в деморежиме."
            ))
        # Live calls are disabled in this build — no exceptions, ever.
        raise HTTPException(status_code=400, detail=(
            "Живые вызовы отключены: запуск на реальных подключениях будет "
            "доступен после отдельного решения владельца."
        ))
    return selectors


def _plan_run(ctx: AppContext, selectors: dict[str, Optional[str]]) -> dict:
    """Planned models/roles view for budget-preview and 403 payloads."""
    models: list[dict] = []
    for role in RUN_ROLES:
        if role not in selectors:
            continue
        selector = selectors.get(role)
        if selector is None:
            if ctx.demo_mode:
                models.append(_demo_model_plan(role))
            else:
                models.append({
                    "role": role, "connection": None, "model": None,
                    "price_state": "unknown", "price_input_per_1m": None,
                    "price_output_per_1m": None,
                })
            continue
        if selector == "demo" or is_demo_connection_id(selector):
            models.append(_demo_model_plan(role))
            continue
        try:
            cfg = ctx.connections.get(selector)
        except KeyError:
            raise HTTPException(status_code=400, detail=(
                "Подключение не найдено: выберите существующее подключение."
            ))
        price_state = (
            "declared"
            if cfg.price_input_per_1m is not None and cfg.price_output_per_1m is not None
            else "unknown"
        )
        models.append({
            "role": role,
            "connection": cfg.id,
            "model": cfg.default_model or None,
            "price_state": price_state,
            "price_input_per_1m": cfg.price_input_per_1m,
            "price_output_per_1m": cfg.price_output_per_1m,
        })
    return {"models": models}


def _demo_model_plan(role: str) -> dict:
    return {
        "role": role,
        "connection": DEMO_ROLE_CONNECTIONS[role],
        "model": DEMO_MODEL_ID,
        "price_state": "declared",
        "price_input_per_1m": 0.0,
        "price_output_per_1m": 0.0,
    }


def _needs_payment_confirmation(planned: dict) -> bool:
    """Demo providers are free; anything priced > 0 or unknown needs consent."""
    for model in planned.get("models", []):
        if model.get("connection") is not None and not model.get("demo", False):
            if model.get("price_state") != "declared":
                return True
            if (model.get("price_input_per_1m") or 0) > 0:
                return True
            if (model.get("price_output_per_1m") or 0) > 0:
                return True
    return False


def _validate_budget(budget: Optional[Any]) -> dict:
    kwargs: dict[str, Any] = {}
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
    return kwargs


def _mode_limits(mode: str) -> dict:
    spec = STRATEGIES[StrategyLevel(mode)]
    return {
        "max_metric_calls": spec.default_max_metric_calls,
        "max_cost_usd": spec.default_max_cost_usd,
        "max_calls": None,
    }


def _budget_note(mode: str, demo_mode: bool) -> str:
    spec = STRATEGIES[StrategyLevel(mode)]
    note = (
        f"Режим {mode}: {spec.description} Гарантированного жёсткого лимита "
        "нет: при параллельных запросах возможен перерасход, счёт выставляет "
        "провайдер по факту."
    )
    if mode == "DEEP":
        note += (
            " Оценка вызовов: одна оценка (metric call) в DEEP — до "
            "N_примеров × 2 модельных вызовов (seed и оптимизированный "
            "промпт на каждом примере); max_metric_calls ограничивает число "
            "оценок, а не отдельные модельные вызовы."
        )
    if demo_mode:
        note += " ДЕМО: модели подменены, вызовы бесплатны и не выходят в сеть."
    else:
        note += " Живые вызовы отключены в этой сборке: запуск возможен только в деморежиме."
    return note


def _planned_estimate(planned: dict) -> Optional[float]:
    """Rough cost estimate; None when any planned model has unknown price."""
    models = planned.get("models", [])
    if not models:
        return 0.0
    return _estimate_from_models(models)


_ROLE_DEFAULT_MODE = {"task": "DEEP", "reflection": "PRO", "evaluator": "DEEP"}


def _estimate_from_models(models: list[dict]) -> Optional[float]:
    prompt_tokens, completion_tokens = _DEFAULT_TOKENS_PER_CALL_ESTIMATE
    total = 0.0
    for model in models:
        price_in = model.get("price_input_per_1m")
        price_out = model.get("price_output_per_1m")
        if price_in is None or price_out is None:
            return None
        role = model.get("role")
        mode = _ROLE_DEFAULT_MODE.get(role, "PRO")
        calls = STRATEGIES[StrategyLevel(mode)].default_max_metric_calls or 0
        total += calls * (prompt_tokens * price_in + completion_tokens * price_out) / 1_000_000
    return round(total, 6)


def _make_providers_factory(ctx: AppContext) -> Callable[[CostTracker], dict]:
    """Build the per-run providers inside the worker thread (no network)."""
    if ctx.demo_mode:
        def factory(tracker: CostTracker) -> dict:
            return build_demo_providers(budget=tracker.budget, tracker=tracker)
        return factory

    def factory(tracker: CostTracker) -> dict:  # pragma: no cover - unreachable
        raise RuntimeError(
            "Живые вызовы отключены: реальные провайдеры в этой сборке не создаются."
        )

    return factory


def _generate_template_prompt(state, allow_not_ready: bool) -> dict:
    """Deterministic template generation via prompt_gen (workstream A)."""
    try:
        from gepa_studio.prompt_gen import PromptGenerator, PromptNotReadyError
    except ImportError:
        raise HTTPException(status_code=501, detail=(
            "Генератор промптов ещё не подключён (модуль prompt_gen в разработке)."
        ))
    try:
        generator = PromptGenerator(method="template")
        prompt = generator.generate(
            state.spec, state.classification, allow_not_ready=allow_not_ready
        )
    except HTTPException:
        raise
    except Exception as exc:
        if type(exc).__name__ == "PromptNotReadyError":
            raise HTTPException(status_code=400, detail=(
                str(exc) or "Задача не готова к генерации промпта."
            ))
        logger.exception("prompt generation failed for task %s", state.task_id)
        raise HTTPException(status_code=500, detail=(
            "Не удалось сгенерировать промпт: внутренняя ошибка генератора."
        ))
    payload = prompt_to_dict(prompt)
    payload["task_id"] = state.task_id
    return payload
