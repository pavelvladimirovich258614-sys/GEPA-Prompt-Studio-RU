"""Chat-model listing for prompt generation (models-timeout-fix).

Three small, testable pieces on top of the EXISTING metadata path
(``_build_connection_metadata_provider`` / ``list_model_details`` /
``_enrich_model_details_with_catalog`` in ``main.py``):

- :func:`is_chat_model_details` — honest chat-model filter: an explicit
  ``completion_chat`` flag from the provider answer decides; without it the
  known non-chat families (embed/ocr/tts/fim/...) are excluded by model id;
- :func:`chat_model_details_for_connection` — chat details of ONE connection
  with an in-memory TTL cache on the app context
  (``ctx.prompt_chat_models_cache``); a provider failure never raises and
  never leaks provider bodies/secrets (only the exception class name is
  logged);
- :func:`_ensure_prompt_model_registered` — lazy registration of the ONE
  selected model when it really exists in the provider's chat list. Never
  registers an arbitrary string, never touches is_primary/roles/prices;
- :func:`prompt_chat_choices` — the payload of ``POST
  /api/prompt-model-choices``: chat models from ``/v1/models`` merged with
  the connection's own registry entries (registry wins for
  is_primary/roles/model_enabled; prices via bindings' pure helpers).

Nothing here writes to the ModelRegistry except the explicit lazy
registration of the selected model.
"""

from __future__ import annotations

import logging
import time
from typing import Any, Callable, Optional

__all__ = [
    "PROMPT_CHAT_MODELS_TTL_SECONDS",
    "STALE_PROMPT_MODELS_WARNING",
    "is_chat_model_details",
    "chat_model_details_for_connection",
    "prompt_chat_choices",
    "ensure_prompt_model_registered",
    "_ensure_prompt_model_registered",
]

logger = logging.getLogger("gepa_studio.app.chat_models")

#: TTL of the per-connection chat model list cache (seconds).
PROMPT_CHAT_MODELS_TTL_SECONDS = 60.0
#: Short TTL for a FAILED listing: an unavailable provider is not re-queried
#: on every selector load (review RX1 non-blocker: up to 60 s wait each time).
PROMPT_CHAT_MODELS_FAILURE_TTL_SECONDS = 15.0

#: Short Russian warning shown when a provider listing failed.
STALE_PROMPT_MODELS_WARNING = (
    "Не удалось обновить список у провайдера — показаны сохранённые модели"
)

#: Model-id substrings of known NON-chat families (embedding, OCR, speech,
#: moderation, code-FIM, rerank). Used only when the provider answer carries
#: no explicit ``completion_chat`` flag. All voxtral-* models in the live
#: Mistral /v1/models listing are non-chat.
_NON_CHAT_ID_MARKERS = (
    "embed",
    "ocr",
    "tts",
    "transcribe",
    "realtime",
    "moderation",
    "fim",
    "whisper",
    "speech",
    "audio",
    "rerank",
    "voxtral",
)


# ---------------------------------------------------------------------------
# Chat-model filter
# ---------------------------------------------------------------------------

def is_chat_model_details(detail: Any) -> bool:
    """Whether a normalized model detail describes a CHAT model.

    Resolution order (contract §2):
    1. an explicit ``completion_chat`` flag: the normalized
       ``detail["capabilities"]`` list contains ``"completion_chat"`` (True)
       OR the raw provider dict ``detail["metadata"]["capabilities"]`` has a
       boolean ``completion_chat`` — that flag decides both ways;
    2. no flag: ``completion_fim`` = True without chat means non-chat;
    3. fallback by model id (case-insensitive): known non-chat families
       (embed/ocr/tts/transcribe/realtime/moderation/fim/whisper/speech/
       audio/rerank/voxtral) are excluded, everything else is chat.
    """
    if not isinstance(detail, dict):
        return False
    caps = detail.get("capabilities")
    metadata = detail.get("metadata")
    raw_caps: Any = None
    if isinstance(metadata, dict):
        raw_caps = metadata.get("capabilities")

    flag = _explicit_chat_flag(caps, raw_caps)
    if flag is not None:
        return flag

    # No explicit flag: completion_fim without chat is a code-completion-only
    # model, not a chat model.
    if _has_true_capability(caps, raw_caps, "completion_fim"):
        return False

    return _looks_like_chat_model_id(_model_id_of(detail))


def _model_id_of(detail: dict) -> str:
    for key in ("model_id", "id", "model", "name"):
        value = detail.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _explicit_chat_flag(caps: Any, raw_caps: Any) -> Optional[bool]:
    """Explicit completion_chat flag from the normalized or raw caps, or None."""
    if isinstance(caps, (list, tuple, set)):
        if "completion_chat" in caps:
            return True
    elif isinstance(caps, dict):
        value = caps.get("completion_chat")
        if isinstance(value, bool):
            return value
    if isinstance(raw_caps, dict):
        value = raw_caps.get("completion_chat")
        if isinstance(value, bool):
            return value
    return None


def _has_true_capability(caps: Any, raw_caps: Any, name: str) -> bool:
    if isinstance(caps, (list, tuple, set)) and name in caps:
        return True
    if isinstance(caps, dict) and caps.get(name) is True:
        return True
    if isinstance(raw_caps, dict) and raw_caps.get(name) is True:
        return True
    return False


def _looks_like_chat_model_id(model_id: str) -> bool:
    lowered = (model_id or "").strip().lower()
    if not lowered:
        return False
    return not any(marker in lowered for marker in _NON_CHAT_ID_MARKERS)


# ---------------------------------------------------------------------------
# Per-connection chat model details with TTL cache on ctx
# ---------------------------------------------------------------------------

def _cache_of(ctx: Any) -> dict:
    """The app-context cache dict (created lazily when the ctx predates it)."""
    cache = getattr(ctx, "prompt_chat_models_cache", None)
    if not isinstance(cache, dict):
        cache = {}
        try:
            ctx.prompt_chat_models_cache = cache
        except Exception:  # pragma: no cover - unusual ctx object in tests
            pass
    return cache


def chat_model_details_for_connection(
    ctx: Any, cfg: Any, *, refresh: bool = False,
) -> tuple[list[dict], bool]:
    """Chat model details of ONE connection: ``(details, failed)``.

    Uses the existing metadata provider path (a plain GET /v1/models, no
    generation tokens). The result is cached in ``ctx.prompt_chat_models_cache``
    by connection id for ``PROMPT_CHAT_MODELS_TTL_SECONDS``; ``refresh=True``
    ignores the cached value for this connection.

    On any provider/network error returns ``([], True)`` — the caller falls
    back to the registry entries and marks the answer stale. Only the
    exception CLASS name is logged: provider bodies, headers and keys never
    reach logs or responses.
    """
    cache = _cache_of(ctx)
    connection_id = str(getattr(cfg, "id", "") or "")
    now = time.monotonic()
    if not refresh:
        cached = cache.get(connection_id)
        if isinstance(cached, dict):
            at = cached.get("at")
            details = cached.get("details")
            failed = bool(cached.get("failed"))
            ttl = (
                PROMPT_CHAT_MODELS_FAILURE_TTL_SECONDS
                if failed else PROMPT_CHAT_MODELS_TTL_SECONDS
            )
            if (
                isinstance(at, (int, float))
                and (now - at) < ttl
                and isinstance(details, list)
            ):
                return list(details), failed

    # Lazy import: main.py owns the metadata helpers and imports this module.
    from .main import (
        _build_connection_metadata_provider,
        _enrich_model_details_with_catalog,
        _metadata_live_tracker,
    )

    tracker = _metadata_live_tracker()
    try:
        provider = _build_connection_metadata_provider(ctx, cfg, tracker=tracker)
        details = provider.list_model_details()
    except Exception as exc:
        logger.info(
            "prompt model list failed: connection=%s error=%s",
            connection_id, type(exc).__name__,
        )
        cache[connection_id] = {
            "at": time.monotonic(), "details": [], "failed": True,
        }
        return [], True
    try:
        enriched = _enrich_model_details_with_catalog(cfg.provider, details)
    except Exception as exc:  # pragma: no cover - pure enrichment must not fail
        logger.info(
            "prompt model list enrichment failed: connection=%s error=%s",
            connection_id, type(exc).__name__,
        )
        enriched = list(details or [])
    chat_details = [
        item for item in enriched
        if isinstance(item, dict) and is_chat_model_details(item)
    ]
    cache[connection_id] = {
        "at": time.monotonic(), "details": chat_details, "failed": False,
    }
    return list(chat_details), False


# ---------------------------------------------------------------------------
# Choices for POST /api/prompt-model-choices
# ---------------------------------------------------------------------------

def _connection_usable_for_choices(ctx: Any, info: Any) -> bool:
    """Enabled, non-demo, with a saved key, with a supported adapter."""
    from .demo import is_demo_connection_id
    from .main import _adapter_supported_for_connection

    connection_id = str(getattr(info, "id", "") or "")
    if not connection_id or is_demo_connection_id(connection_id):
        return False
    if not bool(getattr(info, "enabled", False)):
        return False
    if not bool(getattr(info, "has_api_key", False)):
        return False
    try:
        cfg = ctx.connections.get(connection_id)
    except Exception:
        return False
    if not bool(getattr(cfg, "enabled", False)):
        return False
    if not _adapter_supported_for_connection(cfg):
        return False
    return True


def _choice_dict(
    cfg: Any,
    model_id: str,
    *,
    detail: Optional[dict] = None,
    entry: Any = None,
) -> dict:
    """One choice element; the registry entry wins for its own fields."""
    from . import bindings

    detail = detail if isinstance(detail, dict) else {}
    context_window = detail.get("context_window")
    context_source = detail.get("context_source")
    if entry is not None:
        if context_window is None:
            context_window = entry.context_window
            context_source = entry.context_source
        elif context_source is None:
            context_source = entry.context_source
    return {
        "connection_id": cfg.id,
        "connection_name": cfg.name,
        "model_id": model_id,
        "context_window": context_window,
        "context_source": context_source,
        "enabled": bool(cfg.enabled),
        "model_enabled": bool(entry.enabled) if entry is not None else True,
        "is_primary": bool(entry.is_primary) if entry is not None else False,
        "roles": sorted(entry.roles) if entry is not None else [],
        "demo": False,
        "adapter_supported": True,
        "price_state": bindings._price_state_for(cfg, model_id, entry),
        "price_input_per_1m": bindings._price_input_for(cfg, model_id, entry),
        "price_output_per_1m": bindings._price_output_for(cfg, model_id, entry),
    }


def prompt_chat_choices(ctx: Any, *, refresh: bool = False) -> dict:
    """Payload of ``POST /api/prompt-model-choices``.

    Union per usable connection (enabled, non-demo, saved key, supported
    adapter) of the provider's CHAT models and the connection's existing
    ModelRegistry entries, deduplicated by ``(connection_id, model_id)``.
    A failed ``/v1/models`` is NOT an error: the registry entries are shown
    with ``stale=true`` and a short Russian warning.

    READ-ONLY: the ModelRegistry is never mutated here.
    """
    merged: dict[tuple[str, str], dict] = {}
    stale = False
    infos = sorted(ctx.connections.list(), key=lambda info: info.id)
    for info in infos:
        if not _connection_usable_for_choices(ctx, info):
            continue
        try:
            cfg = ctx.connections.get(info.id)
        except Exception:  # pragma: no cover - list/get race
            continue
        registry = getattr(ctx, "model_registry", None)
        entries: dict[str, Any] = {}
        if registry is not None:
            try:
                for entry in registry.list_models(cfg.id):
                    entries[entry.model_id] = entry
            except Exception:  # pragma: no cover - registry must not break listing
                entries = {}

        details, failed = chat_model_details_for_connection(
            ctx, cfg, refresh=refresh
        )
        if failed:
            stale = True
        live_by_id: dict[str, dict] = {}
        for detail in details:
            model_id = str(detail.get("model_id") or "").strip()
            if model_id:
                live_by_id[model_id] = detail

        # Registry entries first: the registry record wins for its own fields.
        for model_id, entry in entries.items():
            merged[(cfg.id, model_id)] = _choice_dict(
                cfg, model_id, detail=live_by_id.get(model_id), entry=entry
            )
        for model_id, detail in live_by_id.items():
            key = (cfg.id, model_id)
            if key in merged:
                continue
            merged[key] = _choice_dict(cfg, model_id, detail=detail, entry=None)

    choices = [merged[key] for key in sorted(merged)]
    return {
        "choices": choices,
        "count": len(choices),
        "stale": stale,
        "warning": STALE_PROMPT_MODELS_WARNING if stale else None,
    }


# ---------------------------------------------------------------------------
# Lazy registration of the selected prompt model
# ---------------------------------------------------------------------------

def ensure_prompt_model_registered(
    ctx: Any,
    selection: Any,
    fetch_chat_details_callable: Optional[Callable[..., Any]] = None,
) -> None:
    """Register the ONE selected model if it really is a chat model.

    - already in the registry → nothing;
    - demo connection / bad selection → nothing;
    - the model id must be present in the provider's CHAT list (the same
      cached list used by the choices endpoint); an arbitrary string is
      NEVER registered;
    - adds exactly one entry with ``added_manually=False`` and the real
      metadata (context window/source, capabilities) + ``registry.save()``;
    - never touches is_primary, roles, prices or existing entries;
    - every provider/registry error is swallowed (logged by class name): the
      normal binding validation must report its own honest error.
    """
    if not isinstance(selection, dict):
        return
    connection_id = selection.get("connection_id")
    model_id = selection.get("model_id")
    if not isinstance(connection_id, str) or not connection_id.strip():
        return
    if not isinstance(model_id, str) or not model_id.strip():
        return
    connection_id = connection_id.strip()
    model_id = model_id.strip()

    try:
        from .demo import is_demo_connection_id

        if is_demo_connection_id(connection_id):
            return
    except Exception:  # pragma: no cover - demo module always importable
        return

    registry = getattr(ctx, "model_registry", None)
    if registry is None:
        return
    try:
        registry.get(connection_id, model_id)
        return  # already registered — never touch an existing entry
    except KeyError:
        pass
    except Exception as exc:  # pragma: no cover - defensive
        logger.info("prompt model lookup failed: %s", type(exc).__name__)
        return

    try:
        cfg = ctx.connections.get(connection_id)
    except Exception:
        return
    if not bool(getattr(cfg, "enabled", False)):
        return
    try:
        from .main import _adapter_supported_for_connection

        if not _adapter_supported_for_connection(cfg):
            return
    except Exception:  # pragma: no cover - defensive
        return

    try:
        if callable(fetch_chat_details_callable):
            fetched = fetch_chat_details_callable(ctx, cfg)
            if isinstance(fetched, tuple) and len(fetched) == 2:
                fetched = fetched[0]
            details = fetched if isinstance(fetched, list) else []
        else:
            details, _failed = chat_model_details_for_connection(ctx, cfg)
    except Exception as exc:
        logger.info("prompt model list failed: %s", type(exc).__name__)
        return

    detail: Optional[dict] = None
    for item in details or []:
        if not isinstance(item, dict):
            continue
        if str(item.get("model_id") or "").strip() != model_id:
            continue
        if not is_chat_model_details(item):
            continue
        detail = item
        break
    if detail is None:
        return  # not in the provider's chat list → do not invent an entry

    try:
        registry.add_model(
            connection_id,
            model_id,
            added_manually=False,
            context_window=detail.get("context_window"),
            context_source=detail.get("context_source"),
            capabilities=detail.get("capabilities"),
        )
    except ValueError:
        # Race: a parallel request registered the same model first.
        return
    except Exception as exc:  # pragma: no cover - defensive
        logger.info("prompt model registration failed: %s", type(exc).__name__)
        return
    try:
        registry.save()
    except Exception as exc:
        logger.info("prompt model registry save failed: %s", type(exc).__name__)


#: Private alias kept for the route-level contract name.
_ensure_prompt_model_registered = ensure_prompt_model_registered
