"""Sessions and prompt-versions API (workstream A, tasks A1 + A2).

Mounted by the coordinator from main.py via ``register(app)`` (the same
pattern as models_api.py: self-contained router, fresh context per request,
NO imports from main.py). Routes registered here (see §5 of the contract —
none of them duplicates an existing main.py route):

A1 (session continuation after a restart):
- GET /api/tasks/{task_id}/session — the stored/live session snapshot for
  debugging and for the continue flow. A task WITHOUT a stored session
  (stored before this feature) is honestly "view only": restorable=false
  with a Russian note, never an error.

A2 (prompt versions):
- GET  /api/tasks/{task_id}/versions — version list with needs_review;
- POST /api/tasks/{task_id}/versions — a NEW version (source manual|restore);
- GET  /api/versions/{version_id} — one full version (+ needs_review);
- POST /api/versions/{version_id}/restore — copy an old version forward as
  a NEW one (source=restore, parent=version_id); history is append-only;
- GET  /api/versions/{version_id}/export?format=txt|md|json — export
  without secrets (txt = text only; md/json add version metadata);
- DELETE /api/versions/{version_id} — удалить версию (hard delete, без
  перенумерации; 404 на повтор, 409 при активном запуске). Прогоны и
  цепочки хранят только JSON-ссылки prompt_version_id и остаются читаемыми.

Honesty rules implemented here:
- needs_review is computed AT READ TIME: a version whose task_signature
  differs from the CURRENT requirements signature of its task is flagged
  «требует проверки». A version without a signature (legacy row) is NOT
  flagged — no false claims about data we cannot compare.
- Version text and metadata contain no secret material by construction.
- A corrupted task state_json in the history answers 500 with an explicit
  Russian message — never an empty task.
- Live provider calls: none (this module makes no calls at all).
"""

from __future__ import annotations

import json
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import Response
from pydantic import BaseModel

from ..storage import HistoryCorruptedError, make_request_preview
from ..storage.history import PROMPT_VERSION_SOURCES
from ..task.service import SESSION_SNAPSHOT_VERSION
from ..task.spec import requirements_signature
from .schemas import spec_from_state_dict

__all__ = ["sessions_router", "register_sessions_routes", "register"]

sessions_router = APIRouter(tags=["sessions"])

#: Sources allowed on POST /api/tasks/{id}/versions. ``template``/``model``
#: versions are created by prompt generation (main.py, coordinator wiring),
#: ``experiment`` by experiment runs — not by this manual endpoint.
VERSION_CREATE_SOURCES = frozenset({"manual", "restore"})

_VIEW_ONLY_NOTE = (
    "Задача открыта только для просмотра, продолжение невозможно: "
    "сессия не сохранена."
)

_CORRUPTED_TASK_DETAIL = (
    "Данные задачи в истории повреждены (некорректный JSON): задача "
    "не может быть открыта."
)

_EXPORT_FORMATS = ("txt", "md", "json")


def _context(request: Request):
    return request.app.state.context


# ---------------------------------------------------------------------------
# Shared helpers
# ---------------------------------------------------------------------------


def _current_spec(ctx, task_id: str):
    """The CURRENT TaskSpec: live session first, then the stored snapshot.

    Returns ``None`` only for an unknown task. A corrupted stored state
    answers 500 (explicit Russian message), never an empty spec.
    """
    try:
        return ctx.tasks.get(task_id).spec
    except KeyError:
        pass
    try:
        row = ctx.history.get_task(task_id)
    except HistoryCorruptedError:
        raise HTTPException(status_code=500, detail=_CORRUPTED_TASK_DETAIL)
    if row is None:
        return None
    stored = row.get("state") or {}
    if not stored:
        raise HTTPException(status_code=500, detail=_CORRUPTED_TASK_DETAIL)
    try:
        return spec_from_state_dict(stored)
    except ValueError:
        raise HTTPException(status_code=500, detail=_CORRUPTED_TASK_DETAIL)


def _current_signature(ctx, task_id: str) -> Optional[str]:
    """Signature of the task's CURRENT requirements; None when unknown."""
    spec = _current_spec(ctx, task_id)
    if spec is None:
        return None
    try:
        return requirements_signature(spec)
    except ValueError:
        return None


def _needs_review(version: dict, current_signature: Optional[str]) -> bool:
    """True when the version's requirements differ from the CURRENT ones.

    Computed at read time (never stored): a saved version is immutable. A
    version without a task_signature (legacy row) or a task without a
    comparable spec is NOT flagged — we do not claim a review is needed
    when we cannot compare.
    """
    signature = version.get("task_signature")
    if not signature or current_signature is None:
        return False
    return signature != current_signature


def _version_response(
    version: dict, current_signature: Optional[str], *, include_text: bool = False
) -> dict:
    """HTTP shape of one version.

    ``include_text`` adds the full text: the version list keeps the payload
    small (length + preview only), while single-version GET, create and
    restore responses are "полная версия" per the contract.
    """
    text = version.get("text") or ""
    response = {
        "version_id": version["version_id"],
        "task_id": version["task_id"],
        "version_number": version["version_number"],
        "source": version["source"],
        "note": version.get("note"),
        "parent_version_id": version.get("parent_version_id"),
        "task_signature": version.get("task_signature"),
        "created_at": version["created_at"],
        "schema_version": version.get("schema_version", 1),
        "length": len(text),
        "preview": make_request_preview(text),
        "needs_review": _needs_review(version, current_signature),
    }
    if include_text:
        response["text"] = text
    return response


def _ru_version_error(message: str) -> str:
    if "Unknown parent_version_id" in message:
        return "Родительская версия не найдена."
    if "belongs to a different task" in message:
        return "Родительская версия принадлежит другой задаче."
    if "task_id" in message:
        return "Некорректная задача для версии."
    if "text" in message:
        return "Текст промпта не может быть пустым."
    return "Не удалось сохранить версию: проверьте параметры."


# ---------------------------------------------------------------------------
# A1: GET /api/tasks/{task_id}/session
# ---------------------------------------------------------------------------


@sessions_router.get("/api/tasks/{task_id}/session")
def api_get_task_session(task_id: str, request: Request):
    """Session snapshot of the task (for debugging / continue flow).

    Live task -> the current snapshot (from_history=false); otherwise the
    snapshot stored in the task's state_json. A legacy task without a
    stored session is view-only: restorable=false + honest Russian note.
    """
    ctx = _context(request)
    try:
        snapshot = ctx.tasks.export_session(task_id)
    except KeyError:
        snapshot = None
    if snapshot is not None:
        return {
            "task_id": task_id,
            "restorable": True,
            "from_history": False,
            "session": snapshot,
        }
    try:
        row = ctx.history.get_task(task_id)
    except HistoryCorruptedError:
        raise HTTPException(status_code=500, detail=_CORRUPTED_TASK_DETAIL)
    if row is None:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    stored = (row.get("state") or {}).get("session")
    if not isinstance(stored, dict):
        return {
            "task_id": task_id,
            "restorable": False,
            "from_history": True,
            "session": None,
            "note": _VIEW_ONLY_NOTE,
        }
    if stored.get("schema_version") != SESSION_SNAPSHOT_VERSION:
        # The blob exists but is not a valid v1 session snapshot: an honest
        # error (never "view only", never an empty restorable session).
        raise HTTPException(status_code=500, detail=(
            "Данные сессии задачи в истории повреждены: продолжение "
            "невозможно, снимок не соответствует ожидаемому формату."
        ))
    return {
        "task_id": task_id,
        "restorable": True,
        "from_history": True,
        "session": stored,
    }


# ---------------------------------------------------------------------------
# A2: versions of one task
# ---------------------------------------------------------------------------


@sessions_router.get("/api/tasks/{task_id}/versions")
def api_list_versions(task_id: str, request: Request):
    """Version list of the task, ascending by version_number."""
    ctx = _context(request)
    spec = _current_spec(ctx, task_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    current_signature = requirements_signature(spec)
    versions = ctx.history.list_prompt_versions(task_id)
    return {
        "task_id": task_id,
        "current_signature": current_signature,
        "versions": [_version_response(v, current_signature) for v in versions],
    }


class VersionCreateBody(BaseModel):
    text: str
    source: str
    note: Optional[str] = None
    parent_version_id: Optional[str] = None

    model_config = {"extra": "forbid"}  # unknown fields → 400, not silence


@sessions_router.post("/api/tasks/{task_id}/versions", status_code=201)
def api_create_version(task_id: str, body: VersionCreateBody, request: Request):
    """Save a NEW version of the prompt (manual edit or restore-as-new).

    The history is append-only: this never rewrites an existing version.
    The version is stamped with the CURRENT requirements signature so
    later requirement changes flag it needs_review.
    """
    ctx = _context(request)
    spec = _current_spec(ctx, task_id)
    if spec is None:
        raise HTTPException(status_code=404, detail="Задача не найдена.")
    if not isinstance(body.text, str) or not body.text.strip():
        raise HTTPException(status_code=400, detail=(
            "Текст промпта не может быть пустым."
        ))
    if body.source not in VERSION_CREATE_SOURCES:
        raise HTTPException(status_code=400, detail=(
            "Недопустимый источник версии: доступен manual или restore. "
            "Версии template/model создаёт генерация промпта, "
            "experiment — эксперименты."
        ))
    note = (body.note or "").strip() or None
    signature = requirements_signature(spec)
    try:
        version = ctx.history.save_prompt_version(
            task_id,
            body.text,
            source=body.source,
            note=note,
            parent_version_id=body.parent_version_id,
            task_signature=signature,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_ru_version_error(str(exc)))
    return _version_response(version, signature, include_text=True)


# ---------------------------------------------------------------------------
# A2: one version / restore / export
# ---------------------------------------------------------------------------


@sessions_router.get("/api/versions/{version_id}")
def api_get_version(version_id: str, request: Request):
    """One full version (+ needs_review against the current requirements)."""
    ctx = _context(request)
    version = ctx.history.get_prompt_version(version_id)
    if version is None:
        raise HTTPException(status_code=404, detail="Версия не найдена.")
    current_signature = _current_signature(ctx, version["task_id"])
    return _version_response(version, current_signature, include_text=True)


@sessions_router.delete("/api/versions/{version_id}")
def api_delete_version(version_id: str, request: Request):
    """Delete a prompt version (hard delete, no renumbering).

    Runs and chains keep only JSON references to version ids, so their
    history stays readable; a missing version is reported honestly by the
    UI instead of being silently replaced by another version. While a run
    is active, deletion is refused with 409: a running experiment may
    still be about to read the selected version.
    """
    ctx = _context(request)
    runs = getattr(ctx, "runs", None)
    active_run = runs.active_run() if runs is not None else None
    if active_run:
        raise HTTPException(status_code=409, detail=(
            "Нельзя удалить версию, пока выполняется запуск. "
            "Дождитесь завершения или остановите его."
        ))
    version = ctx.history.get_prompt_version(version_id)
    if version is None:
        raise HTTPException(status_code=404, detail="Версия не найдена или уже удалена.")
    task_id = version["task_id"]
    deleted = ctx.history.delete_prompt_version(version_id)
    if not deleted:
        raise HTTPException(status_code=404, detail="Версия не найдена или уже удалена.")
    # Do not resurrect a deleted prompt through the in-memory seed cache:
    # an explicit improve flow must use only what the user still sees.
    seeds = getattr(ctx, "seed_prompts", None)
    if isinstance(seeds, dict):
        seed = seeds.get(task_id)
        if isinstance(seed, dict) and seed.get("version_id") == version_id:
            seeds.pop(task_id, None)
    # The task snapshot in SQLite stores seed_prompt separately from the
    # versions table: clear it too, otherwise a deleted prompt can come back
    # as a silent seed for QUICK/PRO/DEEP after a restart.
    try:
        row = ctx.history.get_task(task_id)
    except HistoryCorruptedError:
        row = None
    if row is not None:
        stored_state = row.get("state")
        if isinstance(stored_state, dict):
            state_copy = dict(stored_state)
            seed_prompt = state_copy.get("seed_prompt")
            if (
                isinstance(seed_prompt, dict)
                and seed_prompt.get("version_id") == version_id
            ):
                state_copy["seed_prompt"] = None
                ctx.history.save_task_snapshot(state_copy)
    remaining = len(ctx.history.list_prompt_versions(task_id))
    return {
        "deleted": True,
        "version_id": version_id,
        "task_id": task_id,
        "remaining": remaining,
    }


@sessions_router.post("/api/versions/{version_id}/restore", status_code=201)
def api_restore_version(version_id: str, request: Request):
    """Copy an old version forward as a NEW version (source=restore).

    Nothing is overwritten: the old version stays, a new row is appended
    with parent_version_id pointing at it.
    """
    ctx = _context(request)
    version = ctx.history.get_prompt_version(version_id)
    if version is None:
        raise HTTPException(status_code=404, detail="Версия не найдена.")
    task_id = version["task_id"]
    spec = _current_spec(ctx, task_id)
    if spec is None:
        raise HTTPException(status_code=404, detail=(
            "Задача этой версии не найдена: восстановление невозможно."
        ))
    signature = requirements_signature(spec)
    try:
        created = ctx.history.save_prompt_version(
            task_id,
            version["text"],
            source="restore",
            note=f"Восстановлено из версии №{version['version_number']}",
            parent_version_id=version_id,
            task_signature=signature,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=_ru_version_error(str(exc)))
    return _version_response(created, signature, include_text=True)


def _version_markdown(version: dict) -> str:
    lines = [
        f"# Промпт — версия №{version['version_number']}",
        "",
        f"- Задача: `{version['task_id']}`",
        f"- Источник: {version['source']}",
        f"- Создана: {version['created_at']}",
    ]
    if version.get("task_signature"):
        lines.append(f"- Подпись требований: `{version['task_signature']}`")
    if version.get("parent_version_id"):
        lines.append(f"- Родительская версия: `{version['parent_version_id']}`")
    if version.get("note"):
        lines.append(f"- Примечание: {version['note']}")
    lines += ["", "---", "", version["text"], ""]
    return "\n".join(lines)


@sessions_router.get("/api/versions/{version_id}/export")
def api_export_version(version_id: str, request: Request, format: str = "txt"):
    """Export one version: txt = text only, md/json = with version metadata.

    No secret material exists in version rows; the export adds nothing but
    the stored public fields.
    """
    ctx = _context(request)
    version = ctx.history.get_prompt_version(version_id)
    if version is None:
        raise HTTPException(status_code=404, detail="Версия не найдена.")
    fmt = (format or "").strip().lower()
    if fmt not in _EXPORT_FORMATS:
        raise HTTPException(status_code=400, detail=(
            "Неизвестный формат экспорта: доступен txt, md или json."
        ))
    if fmt == "txt":
        content = version["text"]
        media = "text/plain; charset=utf-8"
    elif fmt == "md":
        content = _version_markdown(version)
        media = "text/markdown; charset=utf-8"
    else:
        content = json.dumps(version, ensure_ascii=False, indent=2)
        media = "application/json; charset=utf-8"
    return Response(
        content=content,
        media_type=media,
        headers={
            "Content-Disposition": (
                f'attachment; filename="prompt-v{version["version_number"]}'
                f'-{version_id}.{fmt}"'
            )
        },
    )


# ---------------------------------------------------------------------------
# Registration (the coordinator calls this from main.py)
# ---------------------------------------------------------------------------


def register_sessions_routes(app, context=None) -> None:
    """Mount the sessions/versions router on the application.

    ``context`` is accepted for the contract signature register(app, context)
    but intentionally unused: every endpoint reads the fresh context from
    ``app.state.context`` per request (the same object either way).
    """
    del context  # endpoints read app.state.context per request
    app.include_router(sessions_router)


#: Contract alias (.dev_contracts3.md names the registration hook register).
register = register_sessions_routes
