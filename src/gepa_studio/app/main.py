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

import json
import logging
import math
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Callable, Literal, Optional
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.exceptions import HTTPException as StarletteHTTPException

import gepa_studio
from gepa_studio.connections import ConnectionConfig, ConnectionStore
from gepa_studio.models import ModelRegistry
from gepa_studio.registry import ProviderRegistry, price_for_model
from gepa_studio.secrets import SecretStore, default_secret_store
from gepa_studio.storage import HistoryStore, UnsupportedExportFormat, export_run
from gepa_studio.strategies import STRATEGIES, StrategyLevel
from gepa_studio.task import TaskPreparationService, TaskSpecError
from gepa_studio.task.service import TaskPreparationError
from gepa_studio.task.spec import requirements_signature
from gepa_studio.pricing import CostTracker
from gepa_studio.types import (
    AuthType,
    BudgetConfig,
    BudgetExceededError,
    ModelRole,
    UnknownCostError,
)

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
    ChainsUnavailableError,
    RunManager,
    mark_interrupted_runs,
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
        # Server mode (behind a reverse proxy): extra Host names and public
        # origins (https://<domain>) allowed by the request guard. The
        # loopback names stay allowed; defaults remain loopback-only.
        self.allowed_hosts = ALLOWED_HOST_NAMES
        self.public_origins: frozenset[str] = frozenset()
        # Authentication (server mode): None = local loopback mode without
        # login (the local build). Set by the launcher from its own env/CLI.
        self.auth_config = None
        self.tasks = tasks
        self.history = history
        self.connections = connections
        self.model_registry = model_registry
        self.runs = runs
        # Seed prompt of the LAST generation per task (this process only;
        # the authoritative copy lives in the history snapshot).
        self.seed_prompts: dict[str, dict] = {}
        # Chat model list cache per connection (models-timeout-fix):
        # {connection_id: {"at": monotonic, "details": [...]}}; TTL is owned
        # by app/chat_models.py (PROMPT_CHAT_MODELS_TTL_SECONDS).
        self.prompt_chat_models_cache: dict = {}

    @property
    def live_calls_enabled(self) -> bool:
        """Gate view for bindings.live_calls_enabled(context).

        The app's explicit allow_live decision is authoritative; the env
        variable is resolved once by create_app when no explicit flag is
        given. Adding a key never flips this to True.
        """
        return bool(self.allow_live)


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
    allowed_hosts: Optional[Any] = None,
    public_origins: Optional[Any] = None,
    auth_config: Optional[Any] = None,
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
    if allow_live is None:
        raw_live = str(os.environ.get("GEPA_STUDIO_ENABLE_LIVE", "")).strip().lower()
        allow_live = raw_live in ("1", "true", "yes", "on")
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
    if allowed_hosts:
        resolved_hosts = frozenset(
            str(name).strip().lower() for name in allowed_hosts
            if str(name).strip()
        )
        if resolved_hosts:
            # Loopback names always remain allowed (the service listens on
            # 127.0.0.1; the guard must never lock the operator out of the
            # local health check).
            context.allowed_hosts = ALLOWED_HOST_NAMES | resolved_hosts
    if public_origins:
        context.public_origins = frozenset(
            str(origin).strip().rstrip("/").lower()
            for origin in public_origins if str(origin).strip()
        )
        # A public origin's hostname is also a legitimate Host header.
        origin_hosts = frozenset(
            (urlsplit(origin).hostname or "").lower()
            for origin in context.public_origins
        ) - {""}
        if origin_hosts:
            context.allowed_hosts = frozenset(
                context.allowed_hosts | origin_hosts
            )
    context.auth_config = auth_config
    # A fresh process cannot finish runs that were queued/running when the
    # previous process died: mark them interrupted (no automatic rerun).
    try:
        mark_interrupted_runs(history)
    except Exception:  # pragma: no cover - history must not break startup
        logger.exception("failed to mark interrupted runs on startup")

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
    # Authentication routes (login page + /api/auth/*). They are always
    # mounted; without auth_config they only report "auth not required",
    # so the local loopback build behaves exactly as before.
    from .auth import register_auth_routes as _register_auth_routes

    _register_auth_routes(app)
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
        ctx: AppContext = request.app.state.context
        if not _host_allowed(host_header, ctx.allowed_hosts):
            return JSONResponse(status_code=403, content={"detail": (
                "Запрос отклонён: недопустимый адрес (Host). "
                "Разрешены только адреса этого приложения."
            )})
        if ctx.auth_config is not None:
            from . import auth as _auth

            if _auth.auth_required_for_path(request.url.path):
                blocked = _auth.auth_guard_response(ctx.auth_config, request)
                if blocked is not None:
                    return blocked
        if request.method in MUTATING_METHODS:
            # The authoritative comparison target is the request's own Host
            # header (the actual host:port the client used), NOT the
            # configured port: with a dynamically bound port (or a launcher
            # override) they can differ, and a valid same-origin request
            # would be wrongly rejected.
            origin = request.headers.get("origin")
            referer = request.headers.get("referer")
            if origin is not None and not _same_origin(
                origin, host_header, ctx.allowed_hosts, ctx.public_origins
            ):
                return JSONResponse(status_code=403, content={"detail": (
                    "Запрос отклонён: недопустимый источник (Origin). "
                    "Разрешены только адреса этого приложения."
                )})
            if referer is not None and not _same_origin(
                referer, host_header, ctx.allowed_hosts, ctx.public_origins
            ):
                return JSONResponse(status_code=403, content={"detail": (
                    "Запрос отклонён: недопустимый источник (Referer). "
                    "Разрешены только адреса этого приложения."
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
            "auth_required": ctx.auth_config is not None,
            "active_run": ctx.runs.active_run(),
        }

    @app.get("/api/examples")
    def api_examples(request: Request):
        return {"examples": [dict(example) for example in DEMO_EXAMPLES]}

    # ------------------------------------------------------------------
    # UI preferences (server-side theme, NO localStorage/sessionStorage)
    # ------------------------------------------------------------------

    class UiPreferencesBody(BaseModel):
        # Extra fields are rejected (nothing silently ignored); an unknown
        # theme value is answered with 422 from the endpoint itself (the
        # app-level RequestValidationError handler would turn a pydantic
        # error into a generic 400).
        model_config = ConfigDict(extra="forbid")

        theme: str

    @app.get("/api/ui/preferences")
    def api_get_ui_preferences(request: Request):
        ctx: AppContext = request.app.state.context
        return _read_ui_preferences(ctx)

    @app.put("/api/ui/preferences")
    def api_put_ui_preferences(body: UiPreferencesBody, request: Request):
        ctx: AppContext = request.app.state.context
        if body.theme not in _UI_THEME_VALUES:
            raise HTTPException(status_code=422, detail=(
                "Неизвестная тема оформления: доступны system, light или dark."
            ))
        try:
            _write_ui_preferences(ctx, {"theme": body.theme})
        except OSError:
            logger.exception("ui preferences save failed")
            raise HTTPException(status_code=500, detail=(
                "Не удалось сохранить настройки оформления. "
                "Подробности в журнале сервера."
            ))
        return {"theme": body.theme}

    # ------------------------------------------------------------------
    # Favicon / touch icons: PUBLIC (no login) but only these exact files;
    # everything else stays behind authentication. Versioned URLs in the
    # markup + Cache-Control/ETag give sane browser caching.
    # ------------------------------------------------------------------

    _ICONS = (
        ("/favicon.ico", "favicon.ico", "image/x-icon"),
        ("/favicon.svg", "favicon.svg", "image/svg+xml"),
        ("/apple-touch-icon.png", "apple-touch-icon.png", "image/png"),
    )

    def _icon_response(filename: str, media: str):
        path = STATIC_DIR / filename
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Файл не найден.")
        return FileResponse(
            path, media_type=media,
            headers={"Cache-Control": "public, max-age=604800"},
        )

    def _register_icon_route(path: str, filename: str, media: str):
        def endpoint():
            return _icon_response(filename, media)

        app.add_api_route(path, endpoint, methods=["GET"], include_in_schema=False)

    for _icon_path, _icon_file, _icon_media in _ICONS:
        _register_icon_route(_icon_path, _icon_file, _icon_media)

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
        # Simple names and the local vendor/ subfolder only: no other
        # separators, no traversal. Local vendored libraries (e.g. Floating UI)
        # must be servable without CDN.
        if (not re.fullmatch(r"(?:vendor/)?[A-Za-z0-9._-]{1,120}", filename)
                or ".." in filename):
            raise HTTPException(status_code=404, detail="Файл не найден.")
        path = (STATIC_DIR / filename).resolve()
        static_root = STATIC_DIR.resolve()
        if path != static_root and static_root not in path.parents:
            raise HTTPException(status_code=404, detail="Файл не найден.")
        if not path.is_file():
            raise HTTPException(status_code=404, detail="Файл не найден.")
        media = _STATIC_MEDIA.get(path.suffix.lstrip(".").lower(), "application/octet-stream")
        return FileResponse(path, media_type=media)

    @app.get("/static/{file_path:path}", include_in_schema=False)
    def static_prefixed(file_path: str):
        return _serve_static(file_path)

    @app.get("/vendor/{filename}", include_in_schema=False)
    def vendor_prefixed(filename: str):
        # Local vendored libraries referenced as ./vendor/... from index.html.
        return _serve_static("vendor/" + filename)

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

    # ------------------------------------------------------------------
    # Prompt model choices (models-timeout-fix)
    # ------------------------------------------------------------------

    @app.post("/api/prompt-model-choices")
    def api_prompt_model_choices(request: Request, refresh: bool = False):
        """Chat models of the connected providers for the prompt selector.

        POST without a mandatory body; ``?refresh=1`` ignores the per-
        connection cache. Read-only: the ModelRegistry is never modified.
        A failed /v1/models listing is not an error: the registry models are
        returned with stale=true and a short Russian warning.
        """
        ctx: AppContext = request.app.state.context
        from .chat_models import prompt_chat_choices

        return prompt_chat_choices(ctx, refresh=bool(refresh))

    class PromptBody(BaseModel):
        # Model-first default (skill gepa-prompt-ai-flow): the model writes the
        # prompt from the raw user text; the offline template is an explicit
        # opt-in ("generator": "template"), never a silent fallback.
        generator: str = "provider"
        # Offline-only bypass: the readiness gate applies ONLY to the
        # explicit template generator (kept for backward compatibility).
        allow_not_ready: bool = False
        # Provider (model) generation: concrete (connection_id, model_id)
        # pair + the launch-plan confirmation (declared price above zero).
        # Empty selection -> the server auto-selects the role
        # prompt_generator_model / primary model of the first available
        # connection with a saved key.
        selection: Optional[dict[str, Any]] = None
        confirm_paid: bool = False
        confirm_hash: Optional[str] = None
        # Improve flow (additive): the current prompt text as the base + an
        # optional wish. The result is stored as a NEW version (source=model);
        # previous versions are never overwritten.
        improve: bool = False
        base_prompt_text: Optional[str] = None
        improve_note: Optional[str] = None
        # Quality mode of model generation: "pro" (default) = PICCO + Self-
        # Discover draft + Critique & Refine on the same provider instance
        # (2 model calls); "fast" = 1 call. Ignored for the offline template.
        # Invalid values are rejected by validation (422).
        quality: Literal["pro", "fast"] = "pro"

    @app.post("/api/tasks/{task_id}/prompt")
    def api_task_prompt(task_id: str, body: PromptBody, request: Request):
        ctx: AppContext = request.app.state.context
        try:
            state = ctx.tasks.get(task_id)
        except KeyError:
            raise HTTPException(status_code=404, detail=(
                "Задача не найдена или недоступна после перезапуска приложения."
            ))
        if body.generator not in ("template", "provider"):
            raise HTTPException(status_code=400, detail=(
                "Неизвестный генератор: доступны template и provider."
            ))
        # Readiness gate applies ONLY to the explicit offline template: the
        # model works from the raw user text and copes with incomplete input.
        if body.generator == "template" and not state.ready and not body.allow_not_ready:
            raise HTTPException(status_code=400, detail=(
                "Задача не готова к генерации промпта. "
                + (state.status_note or "Ответьте на обязательные вопросы.")
            ))
        version_source = "template"
        version_note = "Сгенерирован шаблонным генератором"
        improving = bool(
            body.generator == "provider"
            and (body.improve or (body.base_prompt_text or "").strip())
        )
        # Honest planned number of model calls: pro without improvement runs
        # two passes (draft + self-critique); fast and improve run ONE pass.
        passes_planned = 2 if (
            body.generator == "provider" and not improving and body.quality == "pro"
        ) else 1
        if body.generator == "provider":
            from . import bindings
            from gepa_studio.prompt_gen import (
                GenerationError,
                PromptGenerator,
                PromptNotReadyError,
            )

            if not bindings.live_calls_enabled(ctx):
                raise HTTPException(status_code=400, detail=_live_gate_closed_detail())
            selection = body.selection
            if not isinstance(selection, dict) or not selection:
                selection = _auto_select_prompt_model(ctx)
                if selection is None:
                    return JSONResponse(status_code=400, content={
                        "detail": (
                            "Выберите подключённую модель для генерации промпта."
                        ),
                        "code": "NO_MODEL_SELECTED",
                    })
            # Lazy registration (models-timeout-fix): a model that really is
            # in the provider's CHAT list (e.g. picked from the refreshed
            # selector) gets its ONE registry entry, so the normal binding
            # validation can pass without a manual «add to catalog» step.
            # Every error is swallowed inside the helper: the validation
            # below keeps reporting its own honest Russian error.
            try:
                from .chat_models import _ensure_prompt_model_registered

                _ensure_prompt_model_registered(ctx, selection)
            except Exception:  # pragma: no cover - helper swallows internally
                logger.info("prompt model lazy registration skipped")
            try:
                bindings.validate_selection(ctx, selection)
                # The planned call count is part of the plan/hash: fast and
                # pro (and improve) confirm hashes are different, the same
                # request repeats the same hash.
                snapshot = bindings.plan_snapshot(
                    ctx, mode="PROMPT",
                    selection_by_role={"prompt_generator": selection},
                    budget={
                        "max_calls": passes_planned,
                        "passes": passes_planned,
                    },
                )
            except bindings.BindingError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            unknown_price = _unknown_price_items(snapshot)
            if unknown_price:
                first_unknown = unknown_price[0]
                return JSONResponse(status_code=400, content={
                    "detail": _unknown_price_detail(unknown_price),
                    "code": "UNKNOWN_MODEL_PRICE",
                    "model_id": first_unknown.get("model_id"),
                    "connection_id": first_unknown.get("connection_id"),
                })
            if _snapshot_needs_confirmation(snapshot):
                if not body.confirm_paid:
                    return JSONResponse(status_code=403, content={
                        "detail": (
                            "Генерация промпта моделью затрагивает модель с "
                            "объявленной ценой выше нуля. Подтвердите запрос "
                            "(confirm_paid=true и confirm_hash из плана)."
                        ),
                        "planned": snapshot,
                    })
                if not body.confirm_hash:
                    return JSONResponse(status_code=403, content={
                        "detail": (
                            "Подтверждение устарело или не передано: подтвердите "
                            "актуальный план запроса (confirm_hash)."
                        ),
                        "planned": snapshot,
                    })
                try:
                    bindings.assert_confirmation(snapshot["hash"], body.confirm_hash)
                except bindings.BindingError as exc:
                    return JSONResponse(status_code=409, content={
                        "detail": str(exc), "planned": snapshot,
                    })
            # Budget bound to the confirmed plan: exactly `passes_planned`
            # calls are allowed and the next call is refused by preflight.
            tracker = CostTracker(budget=BudgetConfig(max_calls=passes_planned))
            # Slow reasoning models: the prompt generator role gets at least
            # PROMPT_GENERATOR_MIN_TIMEOUT_SECONDS per request (the connection
            # setting is the floor). Other roles and chains are unchanged.
            timeout_override = _prompt_generator_timeout_override(ctx, selection)
            try:
                provider = bindings.resolve_provider(
                    ctx, selection, tracker=tracker, role="prompt_generator",
                    timeout_override=timeout_override,
                )
            except bindings.BindingError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            # Improvement base: the explicit prompt text, else the last seed
            # prompt of this task (never invented; nothing is overwritten).
            base_prompt_text = (body.base_prompt_text or "").strip()
            if not base_prompt_text and improving:
                last_seed = ctx.seed_prompts.get(task_id) or {}
                base_prompt_text = str(last_seed.get("prompt_text") or "").strip()
            try:
                prompt = PromptGenerator(
                    provider=provider, method="provider", quality=body.quality,
                ).generate(
                    state.spec, state.classification,
                    allow_not_ready=True,
                    base_prompt_text=base_prompt_text or None,
                    improve=improving,
                    improve_note=body.improve_note,
                )
            except PromptNotReadyError as exc:
                raise HTTPException(status_code=400, detail=(
                    str(exc) or "Задача не готова к генерации промпта."
                ))
            except UnknownCostError:
                # A sent request failed (timeout/network) and its billing is
                # unknown: the budget guard stops the automatic retry. With a
                # DECLARED price this is not «unknown model price» — the user
                # gets an honest timeout/retry explanation instead.
                return _prompt_unknown_cost_response(
                    snapshot, selection,
                    tracker=tracker, passes_planned=passes_planned,
                )
            except BudgetExceededError:
                return _prompt_budget_exceeded_response(selection)
            except GenerationError as exc:
                message = str(exc)
                logger.info("provider prompt generation failed: %s", type(exc).__name__)
                if message.startswith("Модельная генерация промпта не удалась"):
                    raise HTTPException(status_code=502, detail=(
                        "Не удалось получить ответ модели от провайдера: проверьте "
                        "подключение (кнопка «Проверить подключение»), ключ и лимиты."
                    ))
                raise HTTPException(status_code=502, detail=message[:300])
            except Exception as exc:
                logger.exception("provider prompt generation failed unexpectedly")
                raise HTTPException(status_code=502, detail=_ru_provider_live_error(exc))
            prompt_payload = prompt_to_dict(prompt)
            prompt_payload["task_id"] = task_id
            prompt_payload["model_id"] = selection.get("model_id")
            prompt_payload["connection_id"] = selection.get("connection_id")
            prompt_payload["source"] = "model"
            prompt_payload["version_source"] = "model"
            version_source = "model"
            passes_executed = int(getattr(prompt, "passes_executed", 1))
            prompt_payload["quality"] = body.quality
            prompt_payload["passes_executed"] = passes_executed
            if prompt.critique_summary:
                prompt_payload["critique_summary"] = prompt.critique_summary
            model_label = str(selection.get("model_id") or "")
            if passes_executed == 2:
                version_note = (
                    "Сгенерировано моделью " + model_label + ", черновик + самокритика"
                )
            else:
                version_note = (
                    "Сгенерировано моделью " + model_label + " (1 проход)"
                )
        else:
            prompt_payload = _generate_template_prompt(state, body.allow_not_ready)
            prompt_payload["source"] = "template"
            prompt_payload["version_source"] = "template"
            # The offline template makes no model calls; quality is ignored.
            prompt_payload["quality"] = body.quality
            prompt_payload["passes_executed"] = 0
        # A generated prompt becomes an immutable version
        # (source=template|model); runs reference versions instead of text.
        # Append-only: an improvement adds a NEW version, previous ones stay.
        parent_version_id = None
        if improving:
            existing_versions = ctx.history.list_prompt_versions(task_id)
            if existing_versions:
                parent_version_id = existing_versions[-1]["version_id"]
        _version = ctx.history.save_prompt_version(
            task_id,
            prompt_payload.get("prompt_text", ""),
            source=version_source,
            note=version_note,
            parent_version_id=parent_version_id,
            task_signature=requirements_signature(state.spec),
        )
        prompt_payload = dict(prompt_payload)
        prompt_payload["version_id"] = _version["version_id"]
        prompt_payload["version_number"] = _version["version_number"]
        prompt_payload["version_note"] = version_note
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
            "note": _budget_note(mode, ctx.demo_mode, bool(ctx.allow_live)),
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
        # Explicit model choice per role: {role: {connection_id, model_id}}.
        # The concrete (connection, model) pair is validated by bindings.
        selection: Optional[dict[str, Any]] = None
        prompt_version_id: Optional[str] = None
        budget: Optional[BudgetBody] = None
        confirm_paid: bool = False
        confirm_hash: Optional[str] = None
        # Legacy escape hatch: explicit seed prompt overrides the stored one.
        seed_prompt_text: Optional[str] = None

    @app.post("/api/runs")
    def api_create_run(body: RunCreateBody, request: Request):
        ctx: AppContext = request.app.state.context
        return _start_experiment_run(
            ctx,
            task_id=body.task_id,
            mode=body.mode,
            providers=body.providers,
            selection=body.selection,
            prompt_version_id=body.prompt_version_id,
            budget=body.budget,
            confirm_paid=body.confirm_paid,
            confirm_hash=body.confirm_hash,
            seed_prompt_text=body.seed_prompt_text,
        )

    class RerunBody(BaseModel):
        selection: Optional[dict[str, Any]] = None
        budget: Optional[BudgetBody] = None
        prompt_version_id: Optional[str] = None
        confirm_paid: bool = False
        confirm_hash: Optional[str] = None

    @app.post("/api/runs/{run_id}/rerun")
    def api_rerun_run(run_id: str, request: Request, body: Optional[RerunBody] = None):
        """Explicit rerun: creates a NEW run; the old record is untouched."""
        ctx: AppContext = request.app.state.context
        record = ctx.history.get_run(run_id)
        if record is None:
            raise HTTPException(status_code=404, detail="Запуск не найден.")
        body = body or RerunBody()
        params = dict(record.get("params") or {})
        mode = record.get("mode") or params.get("mode")
        if mode == "CHAIN":
            chain_id = params.get("chain_id")
            if not chain_id:
                raise HTTPException(status_code=400, detail=(
                    "У запуска цепочки не сохранён идентификатор цепочки: "
                    "повтор невозможен, создайте запуск цепочки заново."
                ))
            from .chains_api import (
                ChainBudgetBody,
                ChainRunBody,
                start_chain_run_ctx,
            )

            stored_budget = params.get("budget") or {}
            budget_body = None
            if stored_budget:
                budget_body = ChainBudgetBody(
                    max_cost_usd=stored_budget.get("max_cost_usd"),
                    max_calls=stored_budget.get("max_calls"),
                )
            if body.budget is not None:
                budget_body = ChainBudgetBody(
                    max_cost_usd=body.budget.max_cost_usd,
                    max_calls=body.budget.max_calls,
                    max_metric_calls=body.budget.max_metric_calls,
                )
            chain_body = ChainRunBody(
                mode="CHAIN",
                selection=body.selection if body.selection is not None
                else (params.get("selection") or None),
                providers={},
                budget=budget_body,
                confirm_paid=bool(body.confirm_paid),
                confirm_hash=body.confirm_hash,
                resume=False,
            )
            return start_chain_run_ctx(ctx, chain_id, chain_body, rerun_of=run_id)

        task_id = record.get("task_id") or ""
        if not task_id:
            raise HTTPException(status_code=400, detail=(
                "У запуска нет задачи: повтор невозможен."
            ))
        budget_body = body.budget
        if budget_body is None:
            stored_budget = params.get("budget") or {}
            budget_body = BudgetBody(
                max_cost_usd=stored_budget.get("max_cost_usd"),
                max_calls=stored_budget.get("max_calls"),
                max_metric_calls=params.get("max_metric_calls"),
            )
        selection = body.selection if body.selection is not None else (
            params.get("selection") or None
        )
        version_id = body.prompt_version_id
        if version_id is None:
            version_id = params.get("prompt_version_id")
        return _start_experiment_run(
            ctx,
            task_id=task_id,
            mode=mode,
            providers=params.get("providers") or {},
            selection=selection,
            prompt_version_id=version_id,
            budget=budget_body,
            confirm_paid=bool(body.confirm_paid),
            confirm_hash=body.confirm_hash,
            seed_prompt_text=record.get("seed_prompt_text"),
            rerun_of=run_id,
        )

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
        ctx: AppContext = request.app.state.context
        registry = ProviderRegistry()  # honest env-based statuses
        items = []
        for name, spec in sorted(registry.all_specs().items()):
            item = {
                "name": name,
                "title": _PROVIDER_TITLES_RU.get(name, name),
                "status": registry.status_of(name).value,
                "notes": _provider_notes_ru(spec),
            }
            item.update(_provider_catalog_fields(spec))
            # REAL connection state from ConnectionStore (never env vars like
            # MISTRAL_API_KEY): the green «Подключено» badge must be drawn from
            # connected / connection_id, not from the env-based `status`.
            connection_id = _provider_connection_id(ctx, name, spec)
            item["connected"] = connection_id is not None
            item["connection_id"] = connection_id
            items.append(item)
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

    class ConnectionTestBody(BaseModel):
        # Pre-save connection test: URL + key (no provider choice required).
        model_config = ConfigDict(extra="forbid")

        base_url: str = ""
        api_key: Optional[str] = None
        connection_id: Optional[str] = None
        provider: Optional[str] = None
        auth_type: Optional[str] = None
        auth_header_name: Optional[str] = None
        safe_headers: Optional[dict[str, str]] = None

    class SelectedModelBody(BaseModel):
        model_config = ConfigDict(extra="forbid")

        model_id: str
        context_window: Optional[int] = None
        context_source: Optional[str] = None
        price_input_per_1m: Optional[float] = None
        price_output_per_1m: Optional[float] = None
        price_source: Optional[str] = None
        price_declared_at: Optional[str] = None
        capabilities: Optional[list[str]] = None
        metadata: Optional[dict] = None
        added_manually: bool = False

    class ConnectionSaveBody(ConnectionBody):
        # name is optional here: the server derives a readable one if empty.
        name: str = ""
        connection_id: Optional[str] = None
        primary_model_id: Optional[str] = None
        models: list[SelectedModelBody] = Field(default_factory=list)

    @app.post("/api/connections/test")
    def api_test_connection(body: ConnectionTestBody, request: Request):
        """Check URL + key BEFORE saving anything.

        The key is used in memory only for this one GET /models metadata
        request (isolated non-billable tracker) and is never written to the
        SecretStore, logged or returned. For an existing connection an empty
        key field reuses the already stored key. Only the entered Base URL is
        contacted; URLs from the provider answer are never followed.
        """
        ctx: AppContext = request.app.state.context
        from . import bindings

        if not bindings.live_calls_enabled(ctx):
            raise HTTPException(status_code=400, detail=_live_gate_closed_detail())

        existing_cfg = None
        existing_id = (body.connection_id or "").strip() or None
        if existing_id:
            if is_demo_connection_id(existing_id):
                raise HTTPException(status_code=400, detail=(
                    "Демо-подключение доступно только для просмотра: сетевые "
                    "проверки для него не выполняются."
                ))
            try:
                existing_cfg = ctx.connections.get(existing_id)
            except KeyError:
                raise HTTPException(status_code=404, detail="Подключение не найдено.")

        base_url = (body.base_url or "").strip()
        if not base_url and existing_cfg is not None:
            base_url = existing_cfg.base_url
        base_url = _validate_connection_base_url(base_url)

        specs = ProviderRegistry().all_specs()
        provider_name = (body.provider or "").strip().lower()
        if provider_name and provider_name != "custom" and provider_name not in specs:
            raise HTTPException(status_code=400, detail=(
                "Провайдер не найден в каталоге: выберите из списка или "
                "оставьте поле пустым — адрес определится по Base URL."
            ))
        if not provider_name:
            matched = _detect_provider_by_base_url(base_url, specs)
            if matched:
                provider_name = matched
            elif (existing_cfg is not None
                  and (not (body.base_url or "").strip()
                       or base_url == existing_cfg.base_url)):
                provider_name = existing_cfg.provider or "custom"
            else:
                provider_name = "custom"
        spec = specs.get(provider_name)
        if spec is not None and getattr(spec, "protocol", "") != "openai_compatible":
            raise HTTPException(status_code=400, detail=(
                "Провайдер этого подключения не поддерживается: адаптер не "
                "реализован (добавление ключа не делает его рабочим)."
            ))

        if body.auth_type:
            auth_type = _parse_auth_type(body.auth_type)
        elif spec is not None:
            auth_type = _parse_auth_type(_AUTH_TYPE_FROM_STYLE.get(
                getattr(spec, "auth_style", "bearer") or "bearer", "bearer"
            ))
        elif existing_cfg is not None:
            auth_type = existing_cfg.auth_type
        else:
            auth_type = AuthType.BEARER
        auth_header_name = (body.auth_header_name or "").strip() or None
        if auth_type is AuthType.CUSTOM_HEADER and not auth_header_name:
            auth_header_name = (
                getattr(spec, "auth_header_name", None) if spec is not None else None
            ) or (existing_cfg.auth_header_name if existing_cfg is not None else None)
        if auth_type is AuthType.CUSTOM_HEADER and not auth_header_name:
            raise HTTPException(status_code=400, detail=(
                "Для типа авторизации «Особый секретный заголовок» укажите имя "
                "заголовка авторизации."
            ))

        typed_key = (body.api_key or "").strip() if body.api_key is not None else ""
        stored_key = (
            ctx.connections.get_api_key(existing_id)
            if existing_cfg is not None else None
        )
        api_key = typed_key or stored_key
        if auth_type is not AuthType.NONE and not api_key:
            detail = (
                "Сначала сохраните API-ключ для этого подключения."
                if existing_cfg is not None and not typed_key
                else "Укажите API-ключ: без него провайдер не подтвердит доступ."
            )
            raise HTTPException(status_code=400, detail=detail)

        extra_headers: dict[str, str] = {}
        if spec is not None:
            extra_headers.update(dict(getattr(spec, "default_headers", {}) or {}))
        if existing_cfg is not None and existing_cfg.provider == provider_name:
            extra_headers.update(dict(existing_cfg.extra_headers or {}))
        if body.safe_headers:
            extra_headers.update(dict(body.safe_headers))

        default_model = (
            (getattr(spec, "default_model", None) if spec is not None else None)
            or (existing_cfg.default_model if existing_cfg is not None else "")
            or "test-model"
        )
        test_id = existing_cfg.id if existing_cfg is not None else (
            "__test_" + uuid.uuid4().hex[:10]
        )
        test_cfg = ConnectionConfig(
            id=test_id,
            name="Тест подключения",
            provider=provider_name,
            base_url=base_url,
            default_model=default_model,
            auth_type=auth_type,
            auth_header_name=auth_header_name,
            extra_headers=dict(extra_headers),
            safe_header_names=list(extra_headers.keys()),
            max_cost_usd=(existing_cfg.max_cost_usd if existing_cfg is not None else None),
            max_calls=(existing_cfg.max_calls if existing_cfg is not None else None),
            timeout_seconds=(
                existing_cfg.timeout_seconds
                if existing_cfg is not None and existing_cfg.timeout_seconds else 60.0
            ),
            max_retries=0,
            enabled=True,
        )
        problems = test_cfg.validate()
        if problems:
            raise HTTPException(status_code=400, detail=_ru_connection_error("; ".join(problems)))

        secret_header_values = (
            ctx.connections.get_secret_headers(existing_id)
            if existing_cfg is not None else {}
        )
        store_view = _EphemeralSecretStoreView(
            test_id, api_key=api_key, secret_headers=secret_header_values
        )
        tracker = _metadata_live_tracker()
        started = time.monotonic()
        try:
            provider = _build_connection_metadata_provider(
                ctx, test_cfg, tracker=tracker, store=store_view
            )
            details = provider.list_model_details()
        except (BudgetExceededError, UnknownCostError) as exc:
            raise HTTPException(status_code=400, detail=_ru_provider_live_error(exc))
        except Exception as exc:
            logger.info(
                "connection test failed: provider=%s error=%s",
                provider_name, type(exc).__name__,
            )
            return {
                "ok": False,
                "detail": _ru_provider_live_error(exc),
                "latency_ms": int((time.monotonic() - started) * 1000),
                "provider": provider_name,
                "auth_type": auth_type.value,
            }
        details = _enrich_model_details_with_catalog(provider_name, details)
        limit = 500
        return {
            "ok": True,
            "provider": provider_name,
            "auth_type": auth_type.value,
            "base_url": base_url,
            "models": details[:limit],
            "count": len(details),
            "truncated": len(details) > limit,
            "latency_ms": int((time.monotonic() - started) * 1000),
            "note": (
                "Провайдер ответил на запрос списка моделей (метаданные, без "
                "генерации токенов). Ключ не сохранён. Получение списка не "
                "подтверждает работу генерации."
            ),
        }

    @app.post("/api/connections/save")
    def api_save_connection_with_models(body: ConnectionSaveBody, request: Request):
        """Save the connection and the user's selected models in one step.

        The API key goes only to the existing SecretStore. Selected models
        are stored with their real metadata (context window, prices,
        capabilities); availability stays UNKNOWN (listing never confirms
        generation). The user-chosen primary model (primary_model_id, else
        the first explicitly selected one) gets the four text roles;
        vision_model/audio_model are assigned only when the concrete model's
        saved capabilities confirm the modality.
        """
        ctx: AppContext = request.app.state.context
        existing = None
        conn_id = (body.connection_id or "").strip() or None
        if conn_id:
            _reject_demo_connection(ctx, conn_id)
            try:
                existing = ctx.connections.get(conn_id)
            except KeyError:
                raise HTTPException(status_code=404, detail="Подключение не найдено.")
        raw_base_url = (body.base_url or "").strip()
        if not raw_base_url and existing is not None:
            raw_base_url = existing.base_url
        base_url = _validate_connection_base_url(raw_base_url)
        specs = ProviderRegistry().all_specs()
        provided = set(body.model_fields_set)
        provider_name = (body.provider or "").strip().lower()
        if provider_name and provider_name != "custom" and provider_name not in specs:
            raise HTTPException(status_code=400, detail=(
                "Провайдер не найден в каталоге: выберите из списка или "
                "оставьте поле пустым."
            ))
        if not provider_name:
            matched = _detect_provider_by_base_url(base_url, specs)
            if matched:
                provider_name = matched
            elif existing is not None and base_url == existing.base_url:
                provider_name = existing.provider or "custom"
            else:
                provider_name = "custom"
        spec = specs.get(provider_name)

        api_key = (body.api_key or "").strip()
        if body.api_key is not None and not api_key:
            raise HTTPException(status_code=400, detail="Ключ не может быть пустым.")

        selected: list[tuple[str, SelectedModelBody]] = []
        seen: set[str] = set()
        for m in body.models:
            mid = (m.model_id or "").strip()
            if not mid:
                raise HTTPException(status_code=400, detail=(
                    "Model ID не может быть пустым."
                ))
            if mid in seen:
                continue
            seen.add(mid)
            _validate_selected_model_metadata(m)
            selected.append((mid, m))
        selected_ids = [mid for mid, _ in selected]
        primary_id = (body.primary_model_id or "").strip()
        if primary_id and primary_id not in selected_ids:
            if existing is not None and primary_id in {
                e.model_id for e in ctx.model_registry.list_models(conn_id)
            }:
                pass
            else:
                primary_id = ""
        if not primary_id and selected_ids:
            primary_id = selected_ids[0]

        name = (body.name or "").strip()
        if not name:
            name = (existing.name if existing is not None else
                    _auto_connection_name(provider_name, base_url))
        default_model = (body.default_model or "").strip()
        if not default_model:
            if existing is not None:
                # Editing an existing connection keeps its default model unless
                # explicitly changed: the connection's declared tariff belongs
                # to that model and must not silently move to another model.
                default_model = existing.default_model or primary_id
            else:
                default_model = primary_id or ""

        auth_type = (
            _parse_auth_type(body.auth_type) if "auth_type" in provided else
            (_parse_auth_type(_AUTH_TYPE_FROM_STYLE.get(
                getattr(spec, "auth_style", "bearer") or "bearer", "bearer"
            )) if spec is not None else
             (existing.auth_type if existing is not None else AuthType.BEARER))
        )
        auth_header_name = (body.auth_header_name or "").strip() or None
        if auth_header_name is None:
            auth_header_name = (
                (getattr(spec, "auth_header_name", None) if spec is not None else None)
                or (existing.auth_header_name if existing is not None else None)
            )

        try:
            if existing is None:
                safe_headers: dict[str, str] = {}
                if spec is not None:
                    safe_headers.update(dict(getattr(spec, "default_headers", {}) or {}))
                if body.safe_headers:
                    safe_headers.update(dict(body.safe_headers))
                cfg = ConnectionConfig(
                    id="",
                    name=name,
                    provider=provider_name,
                    base_url=base_url,
                    default_model=default_model,
                    auth_type=auth_type,
                    auth_header_name=auth_header_name,
                    extra_headers=dict(safe_headers),
                    safe_header_names=list(safe_headers.keys()),
                    max_cost_usd=body.max_cost_usd,
                    max_calls=body.max_calls,
                    price_input_per_1m=body.price_input_per_1m,
                    price_output_per_1m=body.price_output_per_1m,
                    temperature=body.temperature,
                    max_tokens=body.max_tokens,
                    timeout_seconds=(body.timeout_seconds if body.timeout_seconds else 60.0),
                    max_retries=(body.max_retries if body.max_retries is not None else 3),
                    context_window=body.context_window,
                    enabled=body.enabled,
                )
                created = ctx.connections.create(
                    cfg,
                    api_key=(api_key or None),
                    secret_header_values=(body.secret_headers or None),
                )
                conn_id = created.id
            else:
                fields: dict[str, Any] = {
                    "name": name,
                    "provider": provider_name,
                    "base_url": base_url,
                    "default_model": default_model,
                    "auth_type": auth_type,
                    "auth_header_name": auth_header_name,
                }
                if "safe_headers" in provided:
                    safe_headers = dict(body.safe_headers or {})
                    if provider_name in specs:
                        safe_headers = {
                            **dict(getattr(specs[provider_name], "default_headers", {}) or {}),
                            **safe_headers,
                        }
                    fields["extra_headers"] = safe_headers
                    fields["safe_header_names"] = list(safe_headers.keys())
                elif provider_name != existing.provider and spec is not None:
                    safe_headers = dict(getattr(spec, "default_headers", {}) or {})
                    fields["extra_headers"] = safe_headers
                    fields["safe_header_names"] = list(safe_headers.keys())
                for opt in (
                    "max_cost_usd", "max_calls", "price_input_per_1m",
                    "price_output_per_1m", "temperature", "max_tokens",
                    "timeout_seconds", "max_retries", "context_window", "enabled",
                ):
                    if opt in provided:
                        fields[opt] = getattr(body, opt)
                ctx.connections.update(
                    conn_id,
                    api_key=(api_key or None),
                    secret_header_values=(body.secret_headers or None),
                    **fields,
                )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=_ru_connection_error(str(exc)))

        registry = ctx.model_registry
        for mid, meta in selected:
            try:
                entry = registry.get(conn_id, mid)
                exists = True
            except KeyError:
                entry = registry.add_model(
                    conn_id, mid,
                    added_manually=bool(meta.added_manually),
                    context_window=meta.context_window,
                    context_source=meta.context_source,
                    price_input_per_1m=meta.price_input_per_1m,
                    price_output_per_1m=meta.price_output_per_1m,
                    price_source=meta.price_source,
                    price_declared_at=meta.price_declared_at,
                    capabilities=meta.capabilities,
                    metadata=meta.metadata,
                )
                exists = False
            if exists:
                entry.enabled = True
                registry.set_model_metadata(
                    conn_id, mid,
                    context_window=meta.context_window,
                    context_source=meta.context_source,
                    price_input_per_1m=meta.price_input_per_1m,
                    price_output_per_1m=meta.price_output_per_1m,
                    price_source=meta.price_source,
                    price_declared_at=meta.price_declared_at,
                    capabilities=meta.capabilities,
                    metadata=meta.metadata,
                )
            # Declared per-model catalog price when the provider API gave none.
            if entry.price_input_per_1m is None and entry.price_output_per_1m is None:
                catalog_price = price_for_model(provider_name, mid)
                if catalog_price is not None:
                    entry.price_input_per_1m = catalog_price.input_per_1m
                    entry.price_output_per_1m = catalog_price.output_per_1m
                    entry.price_source = catalog_price.source
                    entry.price_declared_at = catalog_price.declared_at

        if primary_id:
            try:
                primary_entry = registry.get(conn_id, primary_id)
            except KeyError:
                primary_entry = None
            if primary_entry is not None:
                primary_entry.enabled = True
                registry.set_primary(conn_id, primary_id)
        # Capability-honest roles: text roles only on the user-chosen primary;
        # vision_model/audio_model only on a model whose saved capabilities
        # confirm the modality (otherwise the role stays unassigned).
        _apply_saved_connection_roles(registry, conn_id, primary_id, selected_ids)
        try:
            registry.save()
        except Exception:
            logger.exception("model registry save failed")
            raise HTTPException(status_code=500, detail=(
                "Не удалось сохранить каталог моделей. Подробности в журнале сервера."
            ))
        return {
            "connection": _connection_item(ctx, conn_id),
            "models": [e.public_dict() for e in registry.list_models(conn_id)],
            "primary_model_id": primary_id,
        }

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
        # Do not leave orphan ModelEntry records of the deleted connection.
        try:
            orphan_ids = [e.model_id for e in ctx.model_registry.list_models(connection_id)]
            for model_id in orphan_ids:
                ctx.model_registry.remove_model(connection_id, model_id)
            if orphan_ids:
                ctx.model_registry.save()
        except Exception:
            logger.exception("orphan model cleanup failed for connection %s", connection_id)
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

    # ------------------------------------------------------------------
    # Live operations on a saved connection (explicit user action only)
    # ------------------------------------------------------------------

    def _live_connection_or_error(ctx: AppContext, connection_id: str):
        if is_demo_connection_id(connection_id):
            raise HTTPException(status_code=400, detail=(
                "Демо-подключение доступно только для просмотра: сетевые "
                "проверки для него не выполняются."
            ))
        try:
            cfg = ctx.connections.get(connection_id)
        except KeyError:
            raise HTTPException(status_code=404, detail="Подключение не найдено.")
        from .bindings import live_calls_enabled

        if not live_calls_enabled(ctx):
            raise HTTPException(status_code=400, detail=_live_gate_closed_detail())
        if not _adapter_supported_for_connection(cfg):
            raise HTTPException(status_code=400, detail=(
                "Провайдер этого подключения не поддерживается: адаптер не "
                "реализован (добавление ключа не делает его рабочим)."
            ))
        if not cfg.enabled:
            raise HTTPException(status_code=400, detail=(
                "Подключение отключено: включите его перед проверкой."
            ))
        if cfg.auth_type != AuthType.NONE and not ctx.connections.get_api_key(cfg.id):
            raise HTTPException(status_code=400, detail=(
                "Сначала сохраните API-ключ для этого подключения."
            ))
        return cfg

    @app.post("/api/connections/{connection_id}/check")
    def api_check_connection(connection_id: str, request: Request):
        ctx: AppContext = request.app.state.context
        cfg = _live_connection_or_error(ctx, connection_id)
        started = time.monotonic()
        tracker = _metadata_live_tracker()
        try:
            provider = _build_connection_metadata_provider(ctx, cfg, tracker=tracker)
            details = provider.list_model_details()
        except (BudgetExceededError, UnknownCostError) as exc:
            raise HTTPException(status_code=400, detail=_ru_provider_live_error(exc))
        except Exception as exc:
            logger.info(
                "connection %s check failed: %s", connection_id, type(exc).__name__
            )
            return {
                "ok": False,
                "detail": _ru_provider_live_error(exc),
                "latency_ms": int((time.monotonic() - started) * 1000),
            }
        details = _enrich_model_details_with_catalog(cfg.provider, details)
        sample = [item["model_id"] for item in details[:8]]
        return {
            "ok": True,
            "models_count": len(details),
            "sample": sample,
            "model_details": details[:8],
            "latency_ms": int((time.monotonic() - started) * 1000),
            "note": (
                "Провайдер ответил на запрос списка моделей (метаданные, без "
                "генерации токенов). Ключ и Base URL приняты на момент проверки."
            ),
        }

    @app.post("/api/connections/{connection_id}/fetch-models")
    def api_fetch_connection_models(connection_id: str, request: Request):
        ctx: AppContext = request.app.state.context
        cfg = _live_connection_or_error(ctx, connection_id)
        tracker = _metadata_live_tracker()
        try:
            provider = _build_connection_metadata_provider(ctx, cfg, tracker=tracker)
            details = provider.list_model_details()
        except (BudgetExceededError, UnknownCostError) as exc:
            raise HTTPException(status_code=400, detail=_ru_provider_live_error(exc))
        except Exception as exc:
            logger.info(
                "connection %s fetch-models failed: %s",
                connection_id, type(exc).__name__,
            )
            raise HTTPException(status_code=502, detail=_ru_provider_live_error(exc))
        details = _enrich_model_details_with_catalog(cfg.provider, details)
        models = [item["model_id"] for item in details]
        limit = 500
        truncated = len(details) > limit
        return {
            "connection_id": cfg.id,
            "models": models[:limit],
            "model_details": details[:limit],
            "count": len(details),
            "truncated": truncated,
            "note": (
                "Список получен запросом к провайдеру (метаданные, без генерации "
                "токенов). Модели не добавлены в каталог автоматически — "
                "добавьте нужные."
            ),
        }

    return app


# ---------------------------------------------------------------------------
# Helpers (module level so they are unit-testable)
# ---------------------------------------------------------------------------

def _same_origin(
    value: str,
    host_header: str,
    allowed_hosts: Optional[Any] = None,
    public_origins: Optional[Any] = None,
) -> bool:
    """Origin/Referer must be THIS local app.

    Compared against the request's own ``Host`` header: http scheme, host
    127.0.0.1/localhost, and the SAME host:port the request was sent to.
    This is authoritative for any bound port (static or dynamic).
    """
    try:
        parts = urlsplit(value.strip())
    except ValueError:
        return False
    if parts.scheme not in ("http", "https"):
        return False
    names = allowed_hosts if allowed_hosts else ALLOWED_HOST_NAMES
    host = (parts.hostname or "").lower()
    if host not in names:
        return False
    # Server mode: explicit public HTTPS origins (e.g. https://<domain>).
    if public_origins:
        normalized = f"{parts.scheme}://{parts.netloc}".lower()
        allowed_public = {
            str(origin).strip().rstrip("/").lower() for origin in public_origins
        }
        if normalized in allowed_public:
            return True
    if parts.scheme != "http":
        return False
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


def _host_allowed(host_header: str, allowed_hosts: Optional[Any] = None) -> bool:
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
    names = allowed_hosts if allowed_hosts else ALLOWED_HOST_NAMES
    return host in names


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
    # The catalog and the UI form spell the x-api-key value as «x-api-key»,
    # the enum value is x_api_key: accept both spellings.
    normalized = str(value or "").strip().lower().replace("-", "_")
    try:
        return AuthType(normalized)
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
    # Whether the adapter exists (GigaChat/YandexGPT: declared, unsupported).
    item["adapter_supported"] = _adapter_supported_for_connection(cfg)
    # Optional numeric settings shown/edited in the collapsed «Дополнительно».
    for field_name in (
        "temperature", "max_tokens", "timeout_seconds", "max_retries",
        "context_window",
    ):
        item[field_name] = getattr(cfg, field_name, None)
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


_AUTH_TYPE_FROM_STYLE = {
    "bearer": "bearer",
    "x_api_key": "x-api-key",
    "custom_header": "custom_header",
    "none": "none",
}

#: Providers whose protocol has no adapter in this build (declared, never
#: silently simulated).
_UNSUPPORTED_ADAPTER_PROVIDERS = frozenset({"gigachat", "yandexgpt"})


def _live_gate_closed_detail() -> str:
    return (
        "Живые вызовы отключены: облачный режим выключен на этом экземпляре "
        "(запустите приложение с флагом --enable-live)."
    )


class _EphemeralSecretStoreView:
    """In-memory SecretStore facade for the pre-save connection test.

    Nothing is written to disk: the key (typed by the user or already stored
    for an existing connection) is provided to build_provider for the ONE
    metadata request and never persisted or returned.
    """

    def __init__(self, connection_id: str, *, api_key: Optional[str] = None,
                 secret_headers: Optional[dict[str, str]] = None):
        self._connection_id = connection_id
        self._api_key = api_key
        self._secret_headers = dict(secret_headers or {})

    def get_api_key(self, connection_id: str) -> Optional[str]:
        return self._api_key if connection_id == self._connection_id else None

    def get_secret_headers(self, connection_id: str) -> dict[str, str]:
        return (dict(self._secret_headers)
                if connection_id == self._connection_id else {})


def _validate_connection_base_url(base_url: str) -> str:
    """Base URL of a provider connection: http(s), host, no credentials.

    The API key is only ever attached to THIS entered address; userinfo in
    the URL or non-http(s) schemes are rejected before any request.
    """
    text = (base_url or "").strip()
    if not text:
        raise HTTPException(status_code=400, detail=(
            "Укажите Base URL: адрес API провайдера обязателен."
        ))
    if any(ch.isspace() or ord(ch) < 0x20 for ch in text):
        raise HTTPException(status_code=400, detail=(
            "Некорректный Base URL: адрес не должен содержать пробелы и "
            "управляющие символы."
        ))
    try:
        parts = urlsplit(text)
        hostname = parts.hostname
    except ValueError:
        raise HTTPException(status_code=400, detail=(
            "Некорректный Base URL: проверьте адрес API."
        ))
    if parts.scheme not in ("http", "https") or not hostname:
        raise HTTPException(status_code=400, detail=(
            "Некорректный Base URL: укажите полный адрес API, начинающийся с "
            "http:// или https://."
        ))
    if parts.username or parts.password:
        raise HTTPException(status_code=400, detail=(
            "Некорректный Base URL: не указывайте логин и пароль в адресе."
        ))
    return text


def _detect_provider_by_base_url(base_url: str, specs: dict) -> Optional[str]:
    """Known catalog provider whose Base URL matches the entered one."""
    normalized = (base_url or "").strip().rstrip("/").lower()
    if not normalized:
        return None
    for name, spec in specs.items():
        spec_base = (getattr(spec, "base_url", None) or "").strip().rstrip("/").lower()
        if spec_base and spec_base == normalized:
            return name
    return None


def _auto_connection_name(provider_name: str, base_url: str) -> str:
    """Readable default connection name (provider title or URL host)."""
    title = _PROVIDER_TITLES_RU.get((provider_name or "").lower())
    if title:
        return title
    try:
        host = urlsplit(base_url).hostname or ""
    except ValueError:
        host = ""
    if host:
        return "Подключение · " + host
    return "Подключение"


def _enrich_model_details_with_catalog(provider_name: str, details: list[dict]) -> list[dict]:
    """Add declared per-model catalog prices when the API reported none.

    Declared prices are not verified billing and belong only to the exact
    model id (price_for_model). Nothing is invented for unknown models.
    """
    enriched: list[dict] = []
    for raw in details:
        item = dict(raw)
        if item.get("price_input_per_1m") is None or item.get("price_output_per_1m") is None:
            catalog_price = price_for_model(provider_name, item.get("model_id", ""))
            if catalog_price is not None:
                item["price_input_per_1m"] = catalog_price.input_per_1m
                item["price_output_per_1m"] = catalog_price.output_per_1m
                item["price_source"] = catalog_price.source
                item["price_declared_at"] = catalog_price.declared_at
        item.setdefault("price_declared_at", None)
        enriched.append(item)
    return enriched


def _validate_selected_model_metadata(meta) -> None:
    """Validate per-model metadata before any store mutation."""
    if meta.context_window is not None:
        if isinstance(meta.context_window, bool) or not isinstance(meta.context_window, int) \
                or meta.context_window <= 0:
            raise HTTPException(status_code=400, detail=(
                "Размер контекста модели должен быть положительным целым числом."
            ))
    for value, title in (
        (meta.price_input_per_1m, "Цена входных токенов"),
        (meta.price_output_per_1m, "Цена выходных токенов"),
    ):
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)) \
                or math.isnan(value) or math.isinf(value) or value < 0:
            raise HTTPException(status_code=400, detail=(
                f"{title} должна быть конечным числом не меньше нуля."
            ))


def _provider_connection_id(ctx, provider_name: str, spec) -> Optional[str]:
    """ID of the saved connection (ConnectionStore) matching this provider.

    A catalog provider is «connected» when the user has a real saved
    connection for it — matched by the connection's provider name OR by its
    normalized base_url (trailing slash / case insensitive). Environment
    variables like MISTRAL_API_KEY are NOT evidence of a user connection.
    Deterministic choice: enabled first, then with a stored key, then by id.
    """
    provider_key = (provider_name or "").strip().lower()
    if not provider_key or provider_key == "custom":
        return None
    spec_base = _normalize_base_url(getattr(spec, "base_url", None) or "")
    try:
        infos = ctx.connections.list()
    except Exception:  # pragma: no cover - a broken store must not break the catalog
        logger.exception("provider catalog: connections list failed")
        return None
    candidates = []
    for info in infos:
        if (info.provider or "").strip().lower() == provider_key:
            candidates.append(info)
            continue
        if spec_base and _normalize_base_url(info.base_url) == spec_base:
            candidates.append(info)
    if not candidates:
        return None
    candidates.sort(key=lambda info: (
        0 if info.enabled else 1,
        0 if info.has_api_key else 1,
        info.id,
    ))
    return candidates[0].id


def _normalize_base_url(url: str) -> str:
    """Base URL comparison key: trimmed, lower-cased, no trailing slash."""
    return (url or "").strip().rstrip("/").lower()


# ---------------------------------------------------------------------------
# UI preferences: data_dir/ui_preferences.json (theme: system|light|dark)
# ---------------------------------------------------------------------------

_UI_THEME_VALUES = ("system", "light", "dark")
_UI_DEFAULT_THEME = "system"


def _ui_preferences_path(ctx) -> Path:
    return Path(ctx.data_dir) / "ui_preferences.json"


def _read_ui_preferences(ctx) -> dict:
    """Read theme preferences; a missing or corrupted file → safe default.

    Reading never raises 500: a corrupted file is reported to the log and
    treated as «system» (honest default), the next PUT rewrites it atomically.
    """
    path = _ui_preferences_path(ctx)
    if not path.is_file():
        return {"theme": _UI_DEFAULT_THEME}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.warning("ui_preferences.json is unreadable/corrupted; using default theme")
        return {"theme": _UI_DEFAULT_THEME}
    theme = raw.get("theme") if isinstance(raw, dict) else None
    if theme not in _UI_THEME_VALUES:
        theme = _UI_DEFAULT_THEME
    return {"theme": theme}


def _write_ui_preferences(ctx, data: dict) -> Path:
    """Atomic write (tmp + os.replace) inside ctx.data_dir."""
    path = _ui_preferences_path(ctx)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, path)  # atomic on POSIX and Windows
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
    return path


#: Text roles every primary model gets: they need no special modality.
_TEXT_MODEL_ROLES = (
    ModelRole.TASK,
    ModelRole.REFLECTION,
    ModelRole.EVALUATOR,
    ModelRole.PROMPT_GENERATOR,
)

#: Capability tokens that CONFIRM vision/audio support of a concrete model.
#: Only tokens saved from the provider answer (normalize_model_details) or
#: from the entry metadata count — nothing is guessed from the model name.
_VISION_CAPABILITY_TOKENS = frozenset({
    "vision", "image", "images", "input:image", "input:images",
    "image_input", "image_inputs", "input_image",
})
_AUDIO_CAPABILITY_TOKENS = frozenset({
    "audio", "audios", "input:audio", "input:audios",
    "audio_input", "audio_inputs", "input_audio",
})


def _normalize_capability_token(value: str) -> str:
    return str(value).strip().lower().replace(" ", "_")


def _model_capability_tokens(entry) -> set:
    """All capability tokens confirmed for ONE model entry (no guessing).

    Sources: ModelEntry.capabilities (from GET /models) and the saved raw
    metadata (capabilities dict/list, architecture/input_modalities).
    """
    tokens: set = set()
    for cap in (getattr(entry, "capabilities", None) or []):
        if isinstance(cap, str) and cap.strip():
            tokens.add(_normalize_capability_token(cap))
    metadata = getattr(entry, "metadata", None)
    if isinstance(metadata, dict):
        caps = metadata.get("capabilities")
        if isinstance(caps, dict):
            for name, enabled in caps.items():
                if enabled is True and isinstance(name, str):
                    tokens.add(_normalize_capability_token(name))
        elif isinstance(caps, list):
            for item in caps:
                if isinstance(item, str) and item.strip():
                    tokens.add(_normalize_capability_token(item))
        modality_sources = []
        architecture = metadata.get("architecture")
        if isinstance(architecture, dict):
            modality_sources.append(architecture)
        modality_sources.append(metadata)
        for source in modality_sources:
            for kind in ("input_modalities", "output_modalities"):
                values = source.get(kind)
                if not isinstance(values, list):
                    continue
                prefix = kind.split("_")[0]
                for item in values:
                    if isinstance(item, str) and item.strip():
                        tokens.add(
                            f"{prefix}:{_normalize_capability_token(item)}"
                        )
    tokens.discard("")
    return tokens


def _model_supports_media_role(entry, role: ModelRole) -> bool:
    """True only when the model's SAVED capabilities confirm the modality."""
    tokens = _model_capability_tokens(entry)
    if not tokens:
        return False
    if role is ModelRole.VISION:
        return bool(tokens & _VISION_CAPABILITY_TOKENS)
    if role is ModelRole.AUDIO:
        return bool(tokens & _AUDIO_CAPABILITY_TOKENS)
    return False


def _apply_saved_connection_roles(registry, connection_id: str, primary_id: str,
                                  selected_ids: list):
    """Assign roles after POST /api/connections/save (capability-honest).

    - text roles (task/reflection/evaluator/prompt_generator) belong ONLY to
      the user-chosen primary model; the same roles are removed from other
      models of the connection (save is the authority on primary — the old
      «all six roles on primary» behaviour is never repeated). A save
      without a primary (empty models list) leaves existing text roles
      untouched;
    - vision_model / audio_model are assigned ONLY to a model whose saved
      capabilities CONFIRM the modality: the primary if it qualifies,
      otherwise the first explicitly selected model that does (request
      order, deterministic);
    - a media role is never left on a model whose capabilities do not
      confirm it (no junk roles on a text-only primary).
    """
    entries = {e.model_id: e for e in registry.list_models(connection_id)}
    primary = entries.get(primary_id) if primary_id else None
    if primary is not None:
        for role in _TEXT_MODEL_ROLES:
            registry.assign_role(connection_id, primary_id, role)
        # Save is the authority on primary: text roles move to the chosen
        # model only. Without a primary in THIS save (e.g. editing the key
        # or URL with an empty models list) existing text roles are left
        # untouched — nothing is wiped implicitly.
        for mid, entry in entries.items():
            if mid == primary_id:
                continue
            for role in _TEXT_MODEL_ROLES:
                if role in entry.roles:
                    registry.unassign_role(connection_id, mid, role)

    candidates: list = []
    if primary_id:
        candidates.append(primary_id)
    for mid in selected_ids:
        if mid not in candidates:
            candidates.append(mid)

    for role in (ModelRole.VISION, ModelRole.AUDIO):
        target = None
        for mid in candidates:
            entry = entries.get(mid)
            if entry is not None and _model_supports_media_role(entry, role):
                target = mid
                break
        for mid, entry in entries.items():
            if mid == target:
                continue
            if target is not None:
                # the role points to the chosen model only
                if role in entry.roles:
                    registry.unassign_role(connection_id, mid, role)
            elif role in entry.roles and not _model_supports_media_role(entry, role):
                # junk role (assigned by the old all-six-roles behaviour)
                registry.unassign_role(connection_id, mid, role)
        if target is not None:
            registry.assign_role(connection_id, target, role)


def _provider_catalog_fields(spec) -> dict:
    """Autofill metadata for the provider catalog (no secrets)."""
    protocol = getattr(spec, "protocol", "") or ""
    price_in = getattr(spec, "price_input_per_1m", None)
    price_out = getattr(spec, "price_output_per_1m", None)
    style = getattr(spec, "auth_style", "bearer") or "bearer"
    return {
        "protocol": protocol,
        "adapter_supported": protocol == "openai_compatible",
        "base_url": getattr(spec, "base_url", None) or "",
        "default_model": getattr(spec, "default_model", None) or "",
        "auth_type": _AUTH_TYPE_FROM_STYLE.get(style, "bearer"),
        "auth_header_name": getattr(spec, "auth_header_name", None),
        "default_headers": dict(getattr(spec, "default_headers", {}) or {}),
        "price_input_per_1m": price_in,
        "price_output_per_1m": price_out,
        "price_state": (
            "declared" if (price_in is not None and price_out is not None)
            else "unknown"
        ),
    }


def _adapter_supported_for_connection(cfg) -> bool:
    return (cfg.provider or "").strip().lower() not in _UNSUPPORTED_ADAPTER_PROVIDERS


def _ru_provider_live_error(exc: Exception) -> str:
    """Short sanitized Russian message for a failed live provider request.

    Never includes the underlying exception text: provider bodies and
    headers must not leak into the browser (a key could be echoed there).
    """
    from gepa_studio import errors as perr

    if isinstance(exc, UnknownCostError):
        return (
            "Запрос заблокирован политикой неизвестной стоимости: укажите "
            "заявленную цену в подключении."
        )
    if isinstance(exc, BudgetExceededError):
        return (
            "Запрос заблокирован бюджетом подключения или модели: проверьте "
            "лимиты вызовов и стоимости."
        )
    if isinstance(exc, perr.AuthenticationError):
        return (
            "Провайдер отклонил авторизацию (нет ключа или ключ неверен): "
            "проверьте API-ключ и тип авторизации."
        )
    if isinstance(exc, perr.RateLimitError):
        return (
            "Провайдер сообщил о превышении лимита запросов (429). "
            "Повторите позже."
        )
    if isinstance(exc, perr.TimeoutError):
        return (
            "Провайдер не ответил вовремя (таймаут): проверьте Base URL и "
            "доступность сети."
        )
    if isinstance(exc, perr.ServerError):
        return "Ошибка на стороне провайдера (5xx). Повторите позже."
    if isinstance(exc, perr.ProviderError):
        if exc.status_code in (401, 403):
            return (
                "Провайдер отклонил авторизацию (401/403): проверьте API-ключ "
                "и тип авторизации."
            )
        if exc.status_code == 404:
            return (
                "Провайдер вернул 404: проверьте Base URL или доступность "
                "запрошенного эндпоинта."
            )
        return "Провайдер вернул ошибку: проверьте Base URL, ключ и лимиты."
    return (
        "Не удалось связаться с провайдером: проверьте Base URL и "
        "доступность сети."
    )


def _metadata_live_tracker() -> CostTracker:
    """Isolated tracker for ONE metadata request (GET /models).

    The metadata call returns no tokens; the adapter records it as declared
    non-billable. Unknown-price policy is relaxed ONLY for this isolated
    tracker (generation calls and runs keep the default "block"); max_calls=1
    keeps the request single, and connection/model call limits still apply
    through the scoped budgets attached by the factory.
    """
    return CostTracker(
        budget=BudgetConfig(max_calls=1, unknown_cost_policy="allow")
    )


def _build_connection_metadata_provider(
    ctx: AppContext, cfg, *, tracker: CostTracker, store=None,
):
    """Build the provider for a metadata call via the EXISTING factory.

    ``store`` defaults to the app's ConnectionStore; the pre-save test passes
    an in-memory facade so the typed key never touches the SecretStore.
    """
    from gepa_studio.factory import build_provider

    transport = async_transport = None
    tf = getattr(ctx, "provider_transport_factory", None)
    if callable(tf):
        transport = tf()
        async_transport = tf()
    return build_provider(
        cfg, store if store is not None else ctx.connections, tracker=tracker,
        transport=transport, async_transport=async_transport,
    )


def _provider_notes_ru(spec) -> str:
    if getattr(spec, "protocol", "") == "custom_required":
        return (
            "Проприетарный протокол: свой адаптер не реализован, статус не "
            "выше «NOT CONFIGURED». Запуск и проверка недоступны — добавление "
            "ключа не делает провайдера рабочим."
        )
    return (
        "OpenAI-совместимый протокол. «CONFIGURED» означает только наличие "
        "ключа в переменных окружения, а не проверенный вызов. В своих "
        "подключениях доступны проверка соединения и генерация по явному "
        "действию."
    )


def _task_state_dict_for_run(ctx: AppContext, task_id: str) -> Optional[dict]:
    """Current task state, or the stored snapshot after a restart."""
    try:
        return state_to_dict(ctx.tasks.get(task_id))
    except KeyError:
        pass
    row = ctx.history.get_task(task_id)
    if row is None:
        return None
    stored = dict(row.get("state") or {})
    if not stored:
        return None
    stored.setdefault("task_id", task_id)
    stored.setdefault("status", row["status"])
    return stored


def _start_experiment_run(
    ctx: AppContext,
    *,
    task_id: str,
    mode: str,
    providers: Optional[dict[str, str]] = None,
    selection: Optional[dict[str, Any]] = None,
    prompt_version_id: Optional[str] = None,
    budget: Optional[Any] = None,
    confirm_paid: bool = False,
    confirm_hash: Optional[str] = None,
    seed_prompt_text: Optional[str] = None,
    rerun_of: Optional[str] = None,
) -> Response:
    """Validate and start an experiment run (shared by POST /api/runs and
    POST /api/runs/{id}/rerun)."""
    from . import bindings

    if mode not in MODES:
        raise HTTPException(status_code=400, detail=(
            "Неизвестный режим: доступен QUICK, PRO или DEEP."
        ))
    state_dict = _task_state_dict_for_run(ctx, task_id)
    if state_dict is None:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    if state_dict.get("status") != "ready":
        raise HTTPException(status_code=400, detail=(
            "Задача не готова к запуску эксперимента. "
            + str(state_dict.get("status_note") or "")
        ))

    # --- Seed prompt: an immutable version OR the stored seed text --------
    version_id = (prompt_version_id or "").strip() or None
    version_number = None
    seed = ""
    if version_id:
        version = ctx.history.get_prompt_version(version_id)
        if version is None or version.get("task_id") != task_id:
            raise HTTPException(status_code=404, detail=(
                "Версия промпта не найдена у этой задачи: выберите версию "
                "из списка."
            ))
        seed = str(version.get("text") or "").strip()
        if not seed:
            raise HTTPException(status_code=400, detail=(
                "Выбранная версия промпта пуста: выберите другую версию."
            ))
        version_number = version.get("version_number")
    else:
        seed = (seed_prompt_text or "").strip()
        def _live_seed_text(seed_obj: Any) -> str:
            if not isinstance(seed_obj, dict):
                return ""
            seed_version_id = str(seed_obj.get("version_id") or "").strip()
            if seed_version_id:
                existing = ctx.history.get_prompt_version(seed_version_id)
                if existing is None or existing.get("task_id") != task_id:
                    return ""
            return str(seed_obj.get("prompt_text", "") or "").strip()

        if not seed:
            seed = _live_seed_text(ctx.seed_prompts.get(task_id))
        if not seed:
            row = ctx.history.get_task(task_id)
            stored_state = (row or {}).get("state") or {}
            seed = _live_seed_text(stored_state.get("seed_prompt"))
        if not seed:
            raise HTTPException(status_code=400, detail=(
                "Сначала сгенерируйте промпт для задачи (раздел "
                "«Промпт и эксперимент»)."
            ))

    # --- Budget -----------------------------------------------------------
    budget_kwargs = _validate_budget(budget)
    if budget is None and ctx.demo_mode:
        # Generous demo default: the run tracker still meters everything;
        # demo calls are free anyway.
        budget_kwargs.setdefault("max_calls", 200)
    max_metric_calls = getattr(budget, "max_metric_calls", None) if budget else None
    if max_metric_calls is not None and max_metric_calls < 1:
        raise HTTPException(status_code=400, detail=(
            "max_metric_calls должен быть целым числом не меньше 1."
        ))

    # --- Model selection: concrete (connection_id, model_id) pairs ------
    selection_by_role, snapshot = _resolve_launch_plan(
        ctx, mode, selection, providers, budget_kwargs,
    )
    _refuse_unknown_price(snapshot)
    if _snapshot_needs_confirmation(snapshot):
        if not confirm_paid:
            return JSONResponse(status_code=403, content={
                "detail": (
                    "Запуск затрагивает платные модели или модели с "
                    "неизвестной ценой. Подтвердите запуск "
                    "(confirm_paid=true и confirm_hash из плана) или выберите "
                    "демо-провайдеры."
                ),
                "planned": snapshot,
            })
        if not confirm_hash:
            return JSONResponse(status_code=403, content={
                "detail": (
                    "Подтверждение устарело или не передано: подтвердите "
                    "актуальный план запуска (confirm_hash)."
                ),
                "planned": snapshot,
            })
        try:
            bindings.assert_confirmation(snapshot["hash"], confirm_hash)
        except bindings.BindingError as exc:
            return JSONResponse(status_code=409, content={
                "detail": str(exc), "planned": snapshot,
            })

    spec = spec_from_state_dict(state_dict)
    classification = classification_from_state_dict(state_dict)
    if classification is None:
        raise HTTPException(status_code=400, detail=(
            "У задачи нет классификации: запуск невозможен."
        ))
    params = {
        "mode": mode,
        "selection": selection_by_role,
        "providers": dict(providers or {}),
        "budget": budget_kwargs,
        "max_metric_calls": max_metric_calls,
        "confirm_paid": bool(confirm_paid),
        "demo": ctx.demo_mode,
        "prompt_version_id": version_id,
        "prompt_version_number": version_number,
    }
    if rerun_of:
        params["rerun_of"] = rerun_of
    budget_obj = BudgetConfig(**budget_kwargs)
    try:
        run_id = ctx.runs.start(
            task_id=task_id, mode=mode, demo=ctx.demo_mode,
            seed_prompt_text=seed, spec=spec, classification=classification,
            providers_factory=_make_providers_factory(ctx, selection_by_role),
            budget=budget_obj, max_metric_calls=max_metric_calls,
            params=params,
        )
    except ActiveRunExistsError:
        return JSONResponse(status_code=409, content={"detail": (
            "Уже выполняется другой запуск: одновременно возможен только "
            "один. Дождитесь завершения или остановите текущий запуск."
        )})
    except ChainsUnavailableError as exc:
        raise HTTPException(status_code=501, detail=str(exc))
    content: dict[str, Any] = {"run_id": run_id}
    if rerun_of:
        content["rerun_of"] = rerun_of
    return JSONResponse(status_code=202, content=content)


def _selection_from_legacy(ctx: AppContext, role: str, selector: str) -> dict:
    """Map the legacy connection-only selector to a concrete pair."""
    if selector == "demo" or is_demo_connection_id(selector):
        if not ctx.demo_mode:
            raise HTTPException(status_code=400, detail=(
                "Демо-провайдеры доступны только в деморежиме (запуск "
                "приложения с --demo)."
            ))
        return {
            "connection_id": DEMO_ROLE_CONNECTIONS[role],
            "model_id": DEMO_MODEL_ID,
        }
    try:
        cfg = ctx.connections.get(selector)
    except KeyError:
        raise HTTPException(status_code=400, detail=(
            "Подключение не найдено: выберите существующее подключение "
            "или «demo» в деморежиме."
        ))
    model_id = (cfg.default_model or "").strip()
    if not model_id:
        entries = ctx.model_registry.list_models(cfg.id)
        primary = next((e.model_id for e in entries if e.is_primary), None)
        model_id = primary or (entries[0].model_id if entries else "")
    if not model_id:
        raise HTTPException(status_code=400, detail=(
            "У подключения не выбрана модель: укажите connection_id и "
            "model_id для роли «" + role + "»."
        ))
    return {"connection_id": selector, "model_id": model_id}


def _resolve_launch_plan(
    ctx: AppContext,
    mode: str,
    selection: Optional[dict[str, Any]],
    legacy_providers: Optional[dict[str, str]],
    budget_kwargs: dict,
) -> tuple[dict[str, dict], dict]:
    """Resolve {role: {connection_id, model_id}} for the roles mode uses.

    Returns (selection_by_role, plan_snapshot). Roles not used by the mode
    are ignored (never required, never built); every used role must resolve
    to a concrete pair. Raises 400 with a Russian message on any problem
    (including the closed live gate).
    """
    from . import bindings

    roles = _ROLES_BY_MODE[mode]
    if selection is not None and not isinstance(selection, dict):
        raise HTTPException(status_code=400, detail=(
            "Некорректный формат выбора моделей: ожидается объект «роль — "
            "{connection_id, model_id}»."
        ))
    selection_in: dict[str, Any] = {}
    for role, value in (selection or {}).items():
        if value is None:
            continue
        selection_in[role] = value
    unknown_sel = set(selection_in) - set(RUN_ROLES)
    if unknown_sel:
        raise HTTPException(status_code=400, detail=(
            "Неизвестные роли моделей: " + ", ".join(sorted(unknown_sel))
            + ". Доступны: task, reflection, evaluator."
        ))
    legacy = dict(legacy_providers or {})
    unknown_legacy = set(legacy) - set(RUN_ROLES)
    if unknown_legacy:
        raise HTTPException(status_code=400, detail=(
            "Неизвестные роли провайдеров: "
            + ", ".join(sorted(unknown_legacy))
            + ". Доступны: task, reflection, evaluator."
        ))

    selections: dict[str, dict] = {}
    for role in roles:
        sel = selection_in.get(role)
        if sel is None:
            legacy_selector = legacy.get(role)
            if legacy_selector:
                sel = _selection_from_legacy(ctx, role, legacy_selector)
            elif ctx.demo_mode:
                sel = {
                    "connection_id": DEMO_ROLE_CONNECTIONS[role],
                    "model_id": DEMO_MODEL_ID,
                }
            else:
                raise HTTPException(status_code=400, detail=(
                    "Не выбраны провайдеры для запуска: для роли «" + role
                    + "» укажите подключение и модель "
                    "(connection_id + model_id)."
                ))
        selections[role] = sel
    if ctx.demo_mode and not selection_in and not legacy:
        # Demo default (compatibility): all three demo roles are available
        # to the runner; explicit choices stay strictly per requested role.
        for role in RUN_ROLES:
            selections.setdefault(role, {
                "connection_id": DEMO_ROLE_CONNECTIONS[role],
                "model_id": DEMO_MODEL_ID,
            })

    try:
        # Closed live gate is the first blocking reason for any real
        # (non-demo) selection: tell the user that, not a secondary detail.
        for sel in selections.values():
            conn = sel.get("connection_id") if isinstance(sel, dict) else None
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
                    "недоступен, пока облачный режим выключен (флаг --enable-live)."
                )
        for sel in selections.values():
            bindings.validate_selection(ctx, sel)  # includes the live gate
        snapshot = bindings.plan_snapshot(
            ctx, mode=mode, selection_by_role=selections,
            budget=budget_kwargs,
        )
    except bindings.BindingError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return selections, snapshot


def _snapshot_needs_confirmation(snapshot: dict) -> bool:
    """True when any planned real role has a DECLARED price above zero.

    Unknown price is not a confirmation question: it is refused separately
    (_refuse_unknown_price) — unknown cost is never treated as free.
    """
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


def _unknown_price_items(snapshot: dict) -> list[dict]:
    """Real roles of a plan whose tariff is NOT declared (unknown != free)."""
    return [
        item for item in snapshot.get("roles", [])
        if not item.get("demo") and item.get("price_state") != "declared"
    ]


def _unknown_price_detail(unknown: list[dict]) -> str:
    names = ", ".join(
        f"{item.get('role')} ({item.get('model_id')})" for item in unknown
    )
    return (
        "Запуск заблокирован: цена модели неизвестна и не считается "
        f"бесплатной (роли: {names}). Укажите объявленную цену в подключении "
        "или выберите модель с известным тарифом."
    )


#: Minimum per-request timeout (seconds) of the prompt generator role: slow
#: reasoning models regularly need more than the connection's default 60 s.
PROMPT_GENERATOR_MIN_TIMEOUT_SECONDS = 180.0


PROMPT_BUDGET_EXCEEDED_DETAIL = (
    "Генерация промпта остановлена лимитом бюджета или числа вызовов: "
    "проверьте лимиты подключения и модели или выберите режим «Быстро» "
    "(1 проход)."
)


def _prompt_generator_timeout_override(ctx: AppContext, selection: Any) -> Optional[float]:
    """Timeout override for the prompt_generator role, or None.

    max(connection.timeout_seconds, PROMPT_GENERATOR_MIN_TIMEOUT_SECONDS).
    Demo/unknown selections (no stored connection) get no override so the
    demo provider keeps its own budget.
    """
    if not isinstance(selection, dict):
        return None
    connection_id = selection.get("connection_id")
    if not isinstance(connection_id, str) or not connection_id.strip():
        return None
    if is_demo_connection_id(connection_id):
        return None
    try:
        cfg = ctx.connections.get(connection_id)
    except Exception:
        return None
    try:
        configured = float(getattr(cfg, "timeout_seconds", None) or 0.0)
    except (TypeError, ValueError):
        configured = 0.0
    if configured != configured:  # NaN guard
        configured = 0.0
    return max(configured, PROMPT_GENERATOR_MIN_TIMEOUT_SECONDS)


def _format_price_value(value: Any) -> str:
    try:
        return f"{float(value):g}"
    except (TypeError, ValueError):
        return str(value)


def _snapshot_role_item(snapshot: Any, role: str) -> dict:
    roles = (snapshot or {}).get("roles") if isinstance(snapshot, dict) else None
    for item in roles or []:
        if isinstance(item, dict) and item.get("role") == role:
            return item
    return {}


def _prompt_retry_pass_number(tracker: Any, passes_planned: int) -> Optional[int]:
    """Honest pass number of the failed call: completed passes + 1.

    Counts distinct logical calls that were SENT and succeeded (billable):
    - 0 completed → the failure is inside pass 1 (a sent attempt failed and
      the automatic retry was refused by the unknown-cost policy);
    - 1 completed → pass 1 returned an answer (billing unknown: missing
      usage) and the budget guard refused pass 2.
    Returns None when the number cannot be stated honestly.
    """
    try:
        records = list(getattr(tracker, "records", []) or [])
    except Exception:  # pragma: no cover - defensive
        return None
    completed_ids: set[str] = set()
    ungrouped = 0
    for record in records:
        if not getattr(record, "sent", False):
            continue
        if not getattr(record, "success", False):
            continue
        if not getattr(record, "billable", True):
            continue
        call_id = getattr(record, "logical_call_id", None)
        if call_id is None:
            ungrouped += 1
        else:
            completed_ids.add(str(call_id))
    completed = len(completed_ids) + ungrouped
    try:
        planned = int(passes_planned or 0)
    except (TypeError, ValueError):
        planned = 0
    if planned and completed < planned:
        return completed + 1
    return None


def _prompt_unknown_cost_response(
    snapshot: Any,
    selection: Any,
    *,
    tracker: Any,
    passes_planned: int,
) -> JSONResponse:
    """JSON 400 for UnknownCostError in prompt generation.

    The exception text is NEVER included (it can echo provider details):
    - price NOT declared → code UNKNOWN_MODEL_PRICE (unchanged behaviour);
    - price declared → code PROVIDER_TIMEOUT_RETRY_BLOCKED with an honest
      Russian timeout/retry explanation and the real declared prices.
    """
    model_id = selection.get("model_id") if isinstance(selection, dict) else None
    connection_id = (
        selection.get("connection_id") if isinstance(selection, dict) else None
    )
    item = _snapshot_role_item(snapshot, "prompt_generator")
    logger.info("prompt generation blocked by unknown cost policy: declared=%s",
                item.get("price_state") == "declared")
    price_in = item.get("price_input")
    price_out = item.get("price_output")
    declared = (
        item.get("price_state") == "declared"
        and price_in is not None
        and price_out is not None
    )
    if not declared:
        unknown_item = item or {
            "role": "prompt_generator",
            "model_id": model_id,
            "connection_id": connection_id,
        }
        return JSONResponse(status_code=400, content={
            "detail": _unknown_price_detail([unknown_item]),
            "code": "UNKNOWN_MODEL_PRICE",
            "model_id": model_id,
            "connection_id": connection_id,
        })
    pass_number = _prompt_retry_pass_number(tracker, passes_planned)
    pass_phrase = f" на проходе {pass_number}" if pass_number else ""
    detail = (
        "Модель не ответила вовремя (таймаут или сбой сети)"
        f"{pass_phrase}. Автоповтор остановлен защитой бюджета: стоимость "
        "уже отправленного запроса неизвестна. Ваша цена "
        f"${_format_price_value(price_in)}/${_format_price_value(price_out)} "
        "сохранена — попробуйте ещё раз или выберите режим «Быстро» "
        "(1 проход), он быстрее."
    )
    return JSONResponse(status_code=400, content={
        "detail": detail,
        "code": "PROVIDER_TIMEOUT_RETRY_BLOCKED",
        "model_id": model_id,
        "connection_id": connection_id,
        "pass_number": pass_number,
    })


def _prompt_budget_exceeded_response(selection: Any) -> JSONResponse:
    """JSON 400 for BudgetExceededError in prompt generation (no internals)."""
    logger.info("prompt generation blocked by budget limit")
    return JSONResponse(status_code=400, content={
        "detail": PROMPT_BUDGET_EXCEEDED_DETAIL,
        "code": "BUDGET_LIMIT_EXCEEDED",
        "model_id": selection.get("model_id") if isinstance(selection, dict) else None,
        "connection_id": (
            selection.get("connection_id") if isinstance(selection, dict) else None
        ),
    })


def _refuse_unknown_price(snapshot: dict) -> None:
    """Block the launch when a real model has no declared tariff.

    The default policy treats unknown cost as a BLOCK (never as free);
    confirming here would promise a run that would be stopped at the first
    call anyway.
    """
    unknown = _unknown_price_items(snapshot)
    if not unknown:
        return
    raise HTTPException(status_code=400, detail=_unknown_price_detail(unknown))


def _auto_select_prompt_model(ctx: AppContext) -> Optional[dict]:
    """Auto-select the model for provider prompt generation.

    Order (honest, no guessing):
    1. a model holding the role prompt_generator_model in an enabled
       connection that has a saved key and a supported adapter (primary
       first, then stable by connection/model id);
    2. the primary (or default) enabled model of the first available
       connection with a saved key and a supported adapter;
    3. in demo mode only — the virtual demo task connection.

    Returns {"connection_id", "model_id"} or None when nothing is usable
    (the caller answers 400 NO_MODEL_SELECTED). No secrets are read out.
    """
    registry = getattr(ctx, "model_registry", None)
    if registry is None:  # pragma: no cover - the app always has a registry
        return None
    try:
        infos = sorted(ctx.connections.list(), key=lambda info: info.id)
    except Exception:  # pragma: no cover - a broken store must not crash
        logger.exception("prompt model auto-select: connections list failed")
        infos = []
    usable_ids: list[str] = []
    for info in infos:
        if not info.enabled or not info.has_api_key:
            continue
        try:
            cfg = ctx.connections.get(info.id)
        except KeyError:  # pragma: no cover - list/get race
            continue
        if not _adapter_supported_for_connection(cfg):
            continue
        usable_ids.append(info.id)
    usable = set(usable_ids)

    # 1) explicit role prompt_generator_model inside a usable connection.
    role_models = [
        entry for entry in registry.models_for_role(ModelRole.PROMPT_GENERATOR)
        if entry.connection_id in usable and entry.enabled
    ]
    if role_models:
        role_models.sort(key=lambda e: (
            0 if e.is_primary else 1, e.connection_id, e.model_id,
        ))
        chosen = role_models[0]
        return {
            "connection_id": chosen.connection_id,
            "model_id": chosen.model_id,
        }

    # 2) primary/default enabled model of the first available connection.
    for connection_id in usable_ids:
        try:
            cfg = ctx.connections.get(connection_id)
        except KeyError:  # pragma: no cover
            continue
        entry = registry.primary_of(connection_id)
        if entry is not None and entry.enabled:
            return {"connection_id": connection_id, "model_id": entry.model_id}
        default_model = (getattr(cfg, "default_model", "") or "").strip()
        if default_model:
            try:
                entry = registry.get(connection_id, default_model)
            except KeyError:
                entry = None
            if entry is not None and entry.enabled:
                return {"connection_id": connection_id, "model_id": entry.model_id}
        enabled_models = sorted(
            (e for e in registry.enabled_models(connection_id)),
            key=lambda e: e.model_id,
        )
        if enabled_models:
            return {
                "connection_id": connection_id,
                "model_id": enabled_models[0].model_id,
            }

    # 3) demo mode: the virtual demo task connection (free, mock provider).
    if getattr(ctx, "demo_mode", False):
        demo_connection_id = DEMO_ROLE_CONNECTIONS.get("task")
        if demo_connection_id:
            return {"connection_id": demo_connection_id, "model_id": DEMO_MODEL_ID}
    return None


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


def _budget_note(mode: str, demo_mode: bool, live_enabled: bool = False) -> str:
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
    elif live_enabled:
        note += (
            " Облачный режим включён: запросы к моделям выполняются только по "
            "вашему явному действию; перед платным запуском подтвердите план."
        )
    else:
        note += (
            " Живые вызовы моделей отключены (запуск без флага --enable-live): "
            "запуск на реальных моделях недоступен."
        )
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


def _make_providers_factory(ctx: AppContext, selection_by_role: dict[str, dict]) -> Callable[[CostTracker], dict]:
    """Build the per-run providers inside the worker thread.

    Every role is resolved through the existing bindings/factory path with
    the run's own tracker (run + connection + model budgets stay scoped).
    Demo selections build the demo providers; real selections require the
    live gate (checked when the run was accepted).
    """
    from . import bindings

    selections = dict(selection_by_role or {})

    def factory(tracker: CostTracker) -> dict:
        providers: dict[str, Any] = {}
        for role, sel in selections.items():
            providers[role] = bindings.resolve_provider(
                ctx, sel, tracker=tracker, role=role,
            )
        return providers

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
