#!/usr/bin/env python
"""Локальный OpenAI-совместимый mock-сервер для E2E-проверок GEPA Studio.

Зачем: интерфейс и API студии должны проверяться end-to-end без реальных
провайдеров, платных запросов и внешней сети. Сервер слушает ТОЛЬКО
127.0.0.1, отвечает детерминированно и никогда не печатает ключи/заголовки
авторизации в логи.

Что отдаёт
----------
``GET <любой путь, оканчивающийся на /models>`` (например ``/v1/models``):
    Список из 5 моделей-фикстур. Поля подобраны под реальный парсер
    ``normalize_model_details`` (``src/gepa_studio/providers/openai_compatible.py``):
      * ``codestral-2508``      — ``max_context_length=256000``, БЕЗ цены;
      * ``zai-glm-5-3-flash``   — ``context_window=1048576``, БЕЗ цены;
      * ``glm-vision-test``     — ``architecture.input_modalities=["text","image"]``
                                  и ``capabilities.vision=true`` (vision определяется);
      * ``whisper-audio-test``  — ``architecture.input_modalities=["audio"]``
                                  и ``capabilities.audio=true`` (audio определяется);
      * ``priced-model-1``      — ``context_window=64000`` и объявленные цены
                                  ``price_input_per_1m=0.5`` / ``price_output_per_1m=1.5``.
    Порядок в ответе: ``codestral-2508`` первым (важно для проверки, что UI
    не делает его «основной» по позиции).

    Дополнительно (аддитивно, к уже перечисленным 5 моделям) — фикстуры
    фильтра чатовых моделей:
      * ``deepseek-v4-1-flash-1017``, ``mistral-5-flash``, ``mistral-5-nano``
        — чатовые: ``context_window=1048576``, без цены,
        ``capabilities={"completion_chat": true, "completion_fim": false}``;
      * ``mistral-embed`` (``context_window=8192``) и ``mistral-ocr-4``
        (``context_window=16384``) — нечатовые:
        ``capabilities={"completion_chat": false, "completion_fim": false}``.

``POST <любой путь, оканчивающийся на /chat/completions>``:
    Детерминированный ответ под реальные парсеры приложения. Режим
    генерации промпта определяется ПО СОДЕРЖИМОМУ сообщений (а не глобальным
    счётчиком — это безопасно при параллельных сценариях):

      * ЧЕРНОВИК (проход 1) — в messages ещё нет ``MOCK_DRAFT_SEED``:
        строгий JSON ``{"prompt_text", "parts", "warnings", "assumptions"}``
        с блоками Цель/Роль/Шаги/Формат, фразой из запроса и маркерами
        ``MOCK_LLM_TAILORED_PROMPT`` + ``MOCK_DRAFT_SEED``;
      * САМОКРИТИКА (проход 2) — в messages УЖЕ есть ``MOCK_DRAFT_SEED``
        (модели передали черновик первого прохода): возвращается финальный
        JSON с маркерами ``MOCK_LLM_TAILORED_PROMPT`` + ``MOCK_CRITIQUE_FINAL``
        (БЕЗ подстроки ``MOCK_DRAFT_SEED`` — E2E однозначно отличает проходы);
      * УЛУЧШЕНИЕ (ACE, ``improve=True``) — в messages есть явные признаки
        улучшения («Пожелание пользователя к улучшению:», «Улучши текущий
        промпт», «Текущий промпт:», «Предыдущий промпт:» и т.п.): возвращается
        JSON с маркерами ``MOCK_LLM_IMPROVED_V2`` + ``MOCK_ACE_IMPROVED``,
        сохранёнными уникальными токенами базового промпта (``chat_id``,
        числовые ID) и эхом пожелания пользователя (``improve_note``);
      * ``FAIL_ONCE_TEST`` в messages — опциональный сбой: ПЕРВЫЙ вызов с этим
        маркером получает HTTP 500 (ошибка провайдера), повторный — обычный
        ответ. Состояние сбоя сбрасывается ``POST /__mock/reset``;
      * ``PROMPT_FAIL_ONCE_500`` в messages — такой же сбой «один раз, потом
        успех» для сценария генерации промпта: ПЕРВЫЙ вызов с маркером →
        HTTP 500 с телом ``{"error": {"message": "mock temporary failure"}}``
        (счётчики и ``calls_log`` инкрементируются как при обычном вызове),
        следующий вызов с тем же маркером — успешный ответ. Сбрасывается
        ``POST /__mock/reset``; без маркера поведение не меняется;
      * анализатор задачи (``ProviderTaskAnalyzer``) — строгий JSON по схеме;
      * рефлексия GEPA (``InstructionProposalSignature``) — улучшенная
        инструкция в обрамлении ```...```;
      * всё остальное — короткий детерминированный текст.
    Для модели ``zai-glm-5-3-flash`` на seed/improve-запросах content отдаётся
    СПИСКОМ чанков (thinking + text) — регрессия на chunked-ответы Mistral GLM;
    для остальных моделей — строкой. Задержка ответа по умолчанию 150 мс
    (``--delay-ms``, для UI 150–250 мс), чтобы было видно состояние загрузки.

``GET /health``:
    ``{"ok": true, "service": "mock-openai", "stats": {...}}`` — для ожидания
    готовности в тестах.

``GET /__mock/stats``:
    ``{"chat_calls": N, "total_calls": N, "last_user_messages": [...],
    "calls_log": [{"model": ..., "messages": [...]}, ...]}`` — счётчик ВСЕХ
    вызовов /chat/completions, последние user messages и журнал последних
    вызовов (до 30, с усечением длинных сообщений). Отладочный локальный
    endpoint, без авторизации и без секретов.

``POST /__mock/reset``:
    Обнуляет счётчики, ``last_user_messages``, ``calls_log`` и состояние
    fail-once (``FAIL_ONCE_TEST``) без перезапуска mock-сервера. Возвращает
    ``{"ok": true, "reset": true, "stats": {...}}``.

Авторизация (mock):
    Ожидается ``Authorization: Bearer <key>`` (или ``x-api-key``).
    Ключ ``wrong-key`` (а также отсутствие ключа) → HTTP 401 с сообщением
    БЕЗ эха ключа. Любой другой непустой ключ принимается.

Запуск::

    ./.venv/Scripts/python.exe scripts/e2e/mock_openai.py --port 8019
    ./.venv/Scripts/python.exe scripts/e2e/mock_openai.py --port 0 --delay-ms 150

``--port 0`` выбирает свободный порт; фактический адрес печатается строкой
``MOCK_OPENAI_READY http://127.0.0.1:<port>``.
"""

from __future__ import annotations

import argparse
import json
import re
import signal
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Optional

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8019
DEFAULT_DELAY_MS = 150

#: Ключ, который mock обязан отклонить (401) — для проверки честной ошибки
#: без утечки значения ключа в текст ошибки.
REJECTED_KEYS = frozenset({"wrong-key"})

#: Маркеры модельного промпта: E2E отличает v1 от улучшенного v2.
MOCK_TAILORED_MARKER = "MOCK_LLM_TAILORED_PROMPT"
MOCK_IMPROVED_MARKER = "MOCK_LLM_IMPROVED_V2"
#: Маркеры двухпроходной генерации (черновик -> самокритика) и ACE-улучшения.
MOCK_DRAFT_SEED_MARKER = "MOCK_DRAFT_SEED"
MOCK_CRITIQUE_FINAL_MARKER = "MOCK_CRITIQUE_FINAL"
MOCK_ACE_IMPROVED_MARKER = "MOCK_ACE_IMPROVED"
#: Маркер опционального сбоя: первый вызов -> HTTP 500, повторный -> норма.
FAIL_ONCE_MARKER = "FAIL_ONCE_TEST"
#: Маркер сбоя генерации промпта «один раз, потом успех» (отдельное
#: состояние; тело ошибки — {\"error\": {\"message\": \"mock temporary failure\"}}).
PROMPT_FAIL_ONCE_MARKER = "PROMPT_FAIL_ONCE_500"

#: Сколько последних user messages храним для /__mock/stats и их лимит длины.
_MAX_LAST_USER_MESSAGES = 12
_MAX_USER_MESSAGE_CHARS = 4000
#: Журнал последних вызовов /chat/completions (calls_log) для E2E.
_MAX_CALLS_LOG = 30
_MAX_CALL_LOG_MESSAGE_CHARS = 8000

#: Задержка ответа на /chat/completions (мс), задаётся из main().
_CHAT_DELAY_SECONDS = DEFAULT_DELAY_MS / 1000.0

#: Простые счётчики для /health и /__mock/stats (диагностика E2E-проверок).
_STATS_LOCK = threading.Lock()
_STATS: dict[str, Any] = {
    "models_requests": 0,
    "chat_requests": 0,
    "chat_calls": 0,
    "rejected_auth": 0,
    # Последние user messages (строки) — список заменяется целиком под локом.
    "last_user_messages": [],
    # Последние вызовы /chat/completions: [{"model": ..., "messages": [...]}].
    "calls_log": [],
}

#: Маркеры, для которых сбой (FAIL_ONCE_TEST / PROMPT_FAIL_ONCE_500) уже
#: произошёл (сбрасывается reset).
_FAIL_ONCE_SEEN: set[str] = set()


def _bump(counter: str) -> None:
    with _STATS_LOCK:
        _STATS[counter] = int(_STATS.get(counter, 0)) + 1


def _reset_stats() -> None:
    """Обнулить все счётчики, журналы и состояние fail-once маркеров."""
    with _STATS_LOCK:
        _STATS["models_requests"] = 0
        _STATS["chat_requests"] = 0
        _STATS["chat_calls"] = 0
        _STATS["rejected_auth"] = 0
        _STATS["last_user_messages"] = []
        _STATS["calls_log"] = []
        _FAIL_ONCE_SEEN.clear()


def _health_stats() -> dict[str, int]:
    with _STATS_LOCK:
        return {
            "models_requests": int(_STATS.get("models_requests", 0)),
            "chat_requests": int(_STATS.get("chat_requests", 0)),
            "chat_calls": int(_STATS.get("chat_calls", 0)),
            "rejected_auth": int(_STATS.get("rejected_auth", 0)),
        }


def _mock_stats() -> dict[str, Any]:
    """Отладочный снимок для GET /__mock/stats (без секретов)."""
    with _STATS_LOCK:
        return {
            "chat_calls": int(_STATS.get("chat_calls", 0)),
            "total_calls": int(_STATS.get("chat_calls", 0)),
            "last_user_messages": list(_STATS.get("last_user_messages") or []),
            "calls_log": [dict(item) for item in (_STATS.get("calls_log") or [])],
        }


def _models_payload() -> dict[str, Any]:
    """Детерминированный список моделей (фикстуры под реальный парсер)."""
    created = 1700000000
    return {
        "object": "list",
        "data": [
            {
                "id": "codestral-2508",
                "object": "model",
                "created": created,
                "owned_by": "mock-openai",
                # max_context_length — один из ключей _CONTEXT_WINDOW_KEYS.
                # Цены намеренно нет: «Цена не указана».
                "max_context_length": 256000,
            },
            {
                "id": "zai-glm-5-3-flash",
                "object": "model",
                "created": created,
                "owned_by": "mock-openai",
                "context_window": 1048576,
                "capabilities": {"completion_chat": True},
            },
            {
                "id": "glm-vision-test",
                "object": "model",
                "created": created,
                "owned_by": "mock-openai",
                "context_window": 131072,
                "architecture": {
                    "input_modalities": ["text", "image"],
                    "output_modalities": ["text"],
                },
                "capabilities": {"vision": True, "completion_chat": True},
            },
            {
                "id": "whisper-audio-test",
                "object": "model",
                "created": created,
                "owned_by": "mock-openai",
                "context_window": 32000,
                "architecture": {
                    "input_modalities": ["audio"],
                    "output_modalities": ["text"],
                },
                "capabilities": {"audio": True},
            },
            {
                "id": "priced-model-1",
                "object": "model",
                "created": created,
                "owned_by": "mock-openai",
                "context_window": 64000,
                # _extract_prices читает price_input_per_1m/price_output_per_1m.
                "price_input_per_1m": 0.5,
                "price_output_per_1m": 1.5,
            },
            # --- аддитивные фикстуры фильтра чатовых моделей (2026-12-26) ---
            # Чатовые модели без цены: context_window читает
            # _extract_context_window, completion_chat=true читает
            # _extract_capabilities и is_chat_model_details.
            {
                "id": "deepseek-v4-1-flash-1017",
                "object": "model",
                "created": created,
                "owned_by": "mock-openai",
                "context_window": 1048576,
                "capabilities": {"completion_chat": True, "completion_fim": False},
            },
            {
                "id": "mistral-5-flash",
                "object": "model",
                "created": created,
                "owned_by": "mock-openai",
                "context_window": 1048576,
                "capabilities": {"completion_chat": True, "completion_fim": False},
            },
            {
                "id": "mistral-5-nano",
                "object": "model",
                "created": created,
                "owned_by": "mock-openai",
                "context_window": 1048576,
                "capabilities": {"completion_chat": True, "completion_fim": False},
            },
            # Нечатовые модели: completion_chat=false, поэтому в
            # detail["capabilities"] (список включённых) они не попадают,
            # а флаг остаётся в metadata["capabilities"].
            {
                "id": "mistral-embed",
                "object": "model",
                "created": created,
                "owned_by": "mock-openai",
                "context_window": 8192,
                "capabilities": {"completion_chat": False, "completion_fim": False},
            },
            {
                "id": "mistral-ocr-4",
                "object": "model",
                "created": created,
                "owned_by": "mock-openai",
                "context_window": 16384,
                "capabilities": {"completion_chat": False, "completion_fim": False},
            },
        ],
    }


def _message_text(content: Any) -> str:
    """Текст сообщения: строка или список частей OpenAI (text parts)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        chunks: list[str] = []
        for part in content:
            if isinstance(part, str):
                chunks.append(part)
            elif isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    chunks.append(text)
        return "\n".join(chunks)
    return ""


def _joined_prompt(body: dict[str, Any]) -> str:
    messages = body.get("messages")
    if not isinstance(messages, list):
        return ""
    parts: list[str] = []
    for message in messages:
        if isinstance(message, dict):
            parts.append(_message_text(message.get("content")))
    return "\n".join(part for part in parts if part)


def _user_messages(body: dict[str, Any]) -> list[str]:
    """Только user-сообщения запроса (в порядке следования)."""
    messages = body.get("messages")
    if not isinstance(messages, list):
        return []
    result: list[str] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        if str(message.get("role") or "").strip().lower() != "user":
            continue
        text = _message_text(message.get("content")).strip()
        if text:
            result.append(text[:_MAX_USER_MESSAGE_CHARS])
    return result


def _truncate_text(value: Any, limit: int) -> str:
    text = str(value if value is not None else "")
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _messages_for_log(body: dict[str, Any]) -> list[dict[str, Any]]:
    """Messages запроса для calls_log (структура сохраняется, текст усечён)."""
    raw = body.get("messages")
    if not isinstance(raw, list):
        return []
    logged: list[dict[str, Any]] = []
    for message in raw:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
        if isinstance(content, str):
            safe_content: Any = _truncate_text(content, _MAX_CALL_LOG_MESSAGE_CHARS)
        elif isinstance(content, list):
            parts: list[Any] = []
            for part in content:
                if isinstance(part, str):
                    parts.append(_truncate_text(part, _MAX_CALL_LOG_MESSAGE_CHARS))
                elif isinstance(part, dict):
                    entry = dict(part)
                    if isinstance(entry.get("text"), str):
                        entry["text"] = _truncate_text(
                            entry["text"], _MAX_CALL_LOG_MESSAGE_CHARS
                        )
                    parts.append(entry)
                else:
                    parts.append(part)
            safe_content = parts
        else:
            safe_content = content
        logged.append({
            "role": message.get("role"),
            "content": safe_content,
        })
    return logged


def _record_chat_call(body: dict[str, Any]) -> None:
    """Учесть вызов /chat/completions: счётчики, user messages и calls_log."""
    messages = _user_messages(body)
    call_entry = {
        "model": str(body.get("model") or ""),
        "messages": _messages_for_log(body),
    }
    with _STATS_LOCK:
        _STATS["chat_requests"] = int(_STATS.get("chat_requests", 0)) + 1
        _STATS["chat_calls"] = int(_STATS.get("chat_calls", 0)) + 1
        if messages:
            bucket = list(_STATS.get("last_user_messages") or [])
            bucket.extend(messages)
            _STATS["last_user_messages"] = bucket[-_MAX_LAST_USER_MESSAGES:]
        log = list(_STATS.get("calls_log") or [])
        log.append(call_entry)
        _STATS["calls_log"] = log[-_MAX_CALLS_LOG:]


# ---------------------------------------------------------------------------
# Ответы под реальные парсеры приложения
# ---------------------------------------------------------------------------

def _analyzer_answer(prompt: str) -> str:
    """Ответ под ProviderTaskAnalyzer (строгий JSON по его схеме)."""
    marker = "Запрос пользователя:"
    idx = prompt.rfind(marker)
    request_text = prompt[idx + len(marker):].strip() if idx >= 0 else prompt.strip()
    first_line = next(
        (line.strip() for line in request_text.splitlines() if line.strip()), ""
    )
    goal: Optional[str] = first_line[:200] if first_line else None
    payload = {
        "goal": goal,
        "audience": None,
        "output_format": None,
        "output_language": None,
        "target_model": None,
        "source_data": [],
        "constraints": [],
        "evaluation_criteria": [],
    }
    return json.dumps(payload, ensure_ascii=False)


# Метки, после которых в мета-промпте генерации идёт сырьё пользователя.
_GOAL_LABELS = (
    "Исходный запрос пользователя",
    "Исходный запрос",
    "Запрос пользователя",
    "Сырой запрос",
    "Текст задачи",
    "Запрос",
)

# Метки, которые останавливают блок сырья (продолжение мета-промпта/схемы).
_GOAL_STOP_LABELS_RE = (
    r"(?:Запрошенные виды артефактов|Цель|Аудитория|Исходные данные|"
    r"Ограничения|Формат результата|Язык результата|Целевая модель|"
    r"Отклонено пользователем|ВНИМАНИЕ|Требования|Верни|Схема|"
    r"Предыдущий промпт|Текущий промпт|Базовый промпт|Улучши|Улучшение)"
)


def _extract_labeled_block(prompt: str, labels: tuple[str, ...]) -> str:
    """Достать значение после метки «Label: ...» до следующей известной метки."""
    for label in labels:
        pattern = re.compile(
            rf"^\s*{re.escape(label)}\s*:\s*(.*?)"
            rf"(?=^\s*{_GOAL_STOP_LABELS_RE}\s*:|\Z)",
            re.IGNORECASE | re.MULTILINE | re.DOTALL,
        )
        match = pattern.search(prompt)
        if not match:
            continue
        value = " ".join(match.group(1).split()).strip()
        if value and value.lower() not in ("не указано", "не указана", "не задано"):
            return value
    return ""


def _clean_goal(value: str) -> str:
    """Нормализовать цель: без кавычек по краям, одна строка, разумная длина."""
    text = " ".join(str(value or "").split()).strip()
    text = text.strip("«»\"'` ")
    text = re.sub(r"^[-–—•]\s*", "", text)
    if len(text) > 400:
        text = text[:397].rstrip() + "…"
    return text or "задача пользователя"


def _extract_goal(prompt: str) -> str:
    """Цель/сырьё из мета-промпта генерации или из текста предыдущего промпта."""
    # 1) Сырьё пользователя в мета-промпте генерации (самый надёжный источник).
    goal = _extract_labeled_block(prompt, _GOAL_LABELS)
    if goal:
        return _clean_goal(goal)
    # 2) Предыдущий промпт (v1) передан как основа для улучшения: строка «Цель: ...».
    match = re.search(
        r"^\s*Цель(?:\s*\([^)]*\))?\s*:\s*(.+)$",
        prompt,
        re.IGNORECASE | re.MULTILINE,
    )
    if match:
        candidate = match.group(1).strip()
        if candidate and candidate.lower() not in ("не указано", "не указана", "не задано"):
            return _clean_goal(candidate)
    # 3) Запасной вариант — первая осмысленная строка запроса.
    for line in prompt.splitlines():
        text = line.strip()
        if text and not text.startswith(("Ты ", "Ты—", "Верни", "{", "}")):
            return _clean_goal(text)
    return _clean_goal(prompt)


#: Явные признаки ACE-улучшения в сообщении (мета-промпт improve / improve_note).
_IMPROVE_MARKERS = (
    "пожелание пользователя к улучшению",
    "улучши текущий промпт",
    "улучши этот промпт",
    "улучши промпт",
    "доработай промпт",
    "текущий промпт:",
    "предыдущий промпт:",
    "базовый промпт:",
    "improve the following prompt",
    "current prompt:",
)

#: Токены-детали, которые ACE/самокритика обязаны сохранить без изменений.
_DETAIL_ID_RE = re.compile(r"\b[a-zA-Z][a-zA-Z0-9]*_ids?\b")
_DETAIL_NUM_RE = re.compile(r"\b\d{4,}\b")
_IMPROVE_NOTE_RE = re.compile(
    r"Пожелание пользователя к улучшению\s*:\s*([^\n]+)", re.IGNORECASE
)


def _detect_generation_mode(prompt: str) -> str:
    """Режим ответа по СОДЕРЖИМОМУ сообщений: improve | critique | draft.

    Порядок важен: явные признаки ACE-улучшения сильнее всего (улучшение
    быстрого черновика содержит и improve-секцию, и ``MOCK_DRAFT_SEED``);
    затем идёт самокритика (в сообщении уже есть черновик с
    ``MOCK_DRAFT_SEED``); иначе — первичный черновик.
    """
    lower = prompt.lower()
    if MOCK_ACE_IMPROVED_MARKER in prompt:
        return "improve"
    if any(marker in lower for marker in _IMPROVE_MARKERS):
        return "improve"
    if MOCK_DRAFT_SEED_MARKER in prompt:
        return "critique"
    if MOCK_IMPROVED_MARKER in prompt:
        return "improve"
    head = prompt[:220].lower().lstrip()
    if head.startswith(("улучш", "доработай", "improve", "enhance", "make it better")):
        if "prompt_text" in lower or "промпт" in head:
            return "improve"
    return "draft"


def _is_improve_request(prompt: str) -> bool:
    """Запрос на ACE-УЛУЧШЕНИЕ промпта (v2) vs черновик/самокритика."""
    return _detect_generation_mode(prompt) == "improve"


def _is_seed_prompt_request(prompt: str) -> bool:
    """Похож ли запрос на генерацию/улучшение исходного промпта (JSON-схема).

    Важно: одного наличия маркеров ``MOCK_*`` недостаточно — сам готовый
    промпт (результат генерации) может уходить в шаг цепочки как обычный
    текст задачи. Признак запроса к генератору — JSON-схема с ``prompt_text``
    или явная мета-инструкция генератора.
    """
    lower = prompt.lower()
    if "prompt_text" in lower:
        return True
    if (
        "генератор исходных" in lower
        or "seed-промпт" in lower
        or "seed промпт" in lower
    ):
        return True
    if "верни строго json" in lower or "строгий json" in lower:
        return "промпт" in lower or "prompt" in lower
    return False


def _kind_pairs(prompt: str) -> list[tuple[str, str]]:
    """Запрошенные виды артефактов: [(artifact_kind, title), ...]."""
    kinds_line = ""
    match = re.search(r"Запрошенные виды артефактов:\s*(.+)", prompt)
    if match:
        kinds_line = match.group(1)
    pairs = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]+)\)", kinds_line)
    result = [(kind.strip(), title.strip()) for kind, title in pairs]
    if not result:
        result = [("text_prompt", "Текстовый промпт")]
    return result


def _seed_v1_text(goal: str, kind: str, title: str) -> str:
    """Содержательный модельный промпт v1 (черновик первого прохода).

    Маркер ``MOCK_DRAFT_SEED`` РЯДОМ с существующими маркерами v1: по его
    наличию в сообщении второго прохода mock понимает, что ему дали черновик
    для самокритики, а E2E отличает проход 1 от прохода 2.
    """
    return (
        f"{MOCK_TAILORED_MARKER} · {MOCK_DRAFT_SEED_MARKER} · v1 (mock-модель, {kind})\n"
        f"Цель: {goal}\n"
        "Роль: Ты — опытный специалист по теме запроса; отвечай на русском языке, "
        "конкретно и по делу.\n"
        "Шаги:\n"
        f"1. Выдели суть запроса и ключевые факты (в запросе прямо сказано: {goal}).\n"
        "2. Не выдумывай отсутствующие сведения: недостающее явно помечай как предположение.\n"
        "3. Реши задачу по шагам, опираясь только на данные пользователя.\n"
        "4. Проверь результат на соответствие цели, тону и ограничениям запроса.\n"
        "Формат: структурированный текст с заголовками и короткими абзацами.\n"
        f"Артефакт: {title}."
    )


def _preserved_details(text: str) -> list[str]:
    """Уникальные токены-детали (chat_id, числовые ID) из текста, без маркеров."""
    details: list[str] = []
    for pattern in (_DETAIL_ID_RE, _DETAIL_NUM_RE):
        for match in pattern.finditer(text or ""):
            token = match.group(0)
            if token.startswith("MOCK_"):
                continue
            if token not in details:
                details.append(token)
            if len(details) >= 8:
                return details
    return details


def _extract_base_prompt(prompt: str) -> str:
    """Текущий (базовый) промпт из improve-сообщения (между <<< >>> или после метки)."""
    match = re.search(
        r"Текущий промпт:\s*\n?<<<\s*\n?(.*?)\n?>>>",
        prompt,
        re.DOTALL,
    )
    if match:
        return match.group(1).strip()
    match = re.search(
        r"(?:Предыдущий|Текущий|Базовый) промпт:\s*\n?(.*?)(?=\n\s*Пожелание пользователя к улучшению|\Z)",
        prompt,
        re.DOTALL | re.IGNORECASE,
    )
    if match:
        return match.group(1).strip()
    return ""


def _extract_improve_note(prompt: str) -> str:
    """Пожелание пользователя к улучшению (improve_note) из сообщения."""
    match = _IMPROVE_NOTE_RE.search(prompt or "")
    if not match:
        return ""
    return " ".join(match.group(1).split()).strip()[:400]


def _seed_critique_text(goal: str, kind: str, title: str, prompt: str) -> str:
    """Финальный промпт после самокритики (проход 2).

    Сохраняет контекст задачи и детали черновика (chat_id и т.п.), НО НЕ
    содержит подстроки ``MOCK_DRAFT_SEED`` — E2E однозначно отличает
    результат второго прохода от первого.
    """
    details = _preserved_details(prompt)
    lines = [
        f"{MOCK_TAILORED_MARKER} · {MOCK_CRITIQUE_FINAL_MARKER} · финальная версия "
        f"после самокритики (mock-модель, {kind})",
        f"Цель: {goal}",
        "Роль: Ты — опытный специалист и критичный редактор; отвечай на русском языке, "
        "точно и по делу.",
        "Шаги:",
        f"1. Сформулируй ключевой запрос одной фразой: {goal}.",
        "2. Собери только подтверждённые факты из запроса; допущения вынеси отдельным списком.",
        "3. Учти краевые случаи и проверь, что порядок шагов не создаёт противоречий.",
        "4. Отредактируй тон и убери воду; проверь, что каждое утверждение опирается на данные.",
        "Формат: заголовок, короткие абзацы, при необходимости маркированный список.",
    ]
    if details:
        lines.append("Сохранённые детали: " + ", ".join(details) + ".")
    lines.append(
        "Критерии проверки: соответствие цели, полнота сырья, отсутствие выдуманных фактов, "
        "ясный и проверяемый формат."
    )
    lines.append(f"Артефакт: {title}.")
    return "\n".join(lines)


def _seed_ace_text(
    goal: str,
    kind: str,
    title: str,
    base_prompt: str,
    note: str,
) -> str:
    """ACE-улучшение: точечные дельты с сохранением деталей и учётом improve_note."""
    base = base_prompt or ""
    details = _preserved_details(base) or _preserved_details(goal)
    lines = [
        f"{MOCK_IMPROVED_MARKER} · {MOCK_ACE_IMPROVED_MARKER} · v2 "
        f"(ACE-улучшение mock-моделью, {kind})",
        f"{MOCK_TAILORED_MARKER} · v1 → точечно улучшено (ACE)",
        f"Цель: {goal}",
        "Роль: Ты — опытный специалист и критичный редактор; отвечай на русском языке, "
        "точно и по делу.",
        "Шаги:",
        f"1. Сформулируй ключевой запрос одной фразой: {goal}.",
        "2. Сохрани без изменений конкретные детали исходного промпта: инструменты, "
        "поля, идентификаторы, пагинацию/дедупликацию, порядок шагов и ограничения.",
        "3. Внеси точечные усиления по пожеланию пользователя, не переписывая промпт с нуля.",
        "4. Проверь, что каждое утверждение опирается на данные, и убери воду.",
        "Формат: заголовок, короткие абзацы, при необходимости маркированный список.",
    ]
    if details:
        lines.append("Сохранённые детали: " + ", ".join(details) + ".")
    if note:
        lines.append("Улучшено по пожеланию пользователя: " + note + ".")
    lines.append(f"Артефакт: {title}.")
    return "\n".join(lines)



def _seed_v2_text(goal: str, kind: str, title: str) -> str:
    """Улучшенный модельный промпт v2: заметно отличается от v1 (для diff)."""
    return (
        f"{MOCK_IMPROVED_MARKER} · v2 (улучшенная mock-моделью версия, {kind})\n"
        f"{MOCK_TAILORED_MARKER} · v1 → доработано\n"
        f"Цель (уточнённая): {goal}\n"
        "Роль: Ты — опытный специалист и критичный редактор; отвечай на русском языке, "
        "точно и по делу.\n"
        "Шаги:\n"
        f"1. Сформулируй ключевой запрос одной фразой: {goal}.\n"
        "2. Собери только подтверждённые факты из запроса; допущения вынеси отдельным списком.\n"
        "3. Составь черновик ответа по структуре и проверь его на полноту.\n"
        "4. Отредактируй тон и убери воду; проверь, что каждое утверждение опирается на данные.\n"
        "Формат: заголовок, короткие абзацы, при необходимости маркированный список.\n"
        "Критерии проверки: соответствие цели, отсутствие выдуманных фактов, ясный следующий шаг.\n"
        f"Артефакт: {title}."
    )


def _seed_prompt_answer(prompt: str) -> str:
    """Ответ под PromptGenerator(method="provider") — строгий JSON.

    Режим выбирается по содержимому сообщений: черновик первого прохода,
    самокритика второго прохода (в сообщении уже есть ``MOCK_DRAFT_SEED``)
    или ACE-улучшение (явные признаки improve / ``improve_note``).
    """
    goal = _extract_goal(prompt)
    mode = _detect_generation_mode(prompt)
    base_prompt = _extract_base_prompt(prompt) if mode == "improve" else ""
    note = _extract_improve_note(prompt) if mode == "improve" else ""
    pairs = _kind_pairs(prompt)
    parts: list[dict[str, str]] = []
    for kind, title in pairs:
        if mode == "improve":
            text = _seed_ace_text(goal, kind, title, base_prompt, note)
        elif mode == "critique":
            text = _seed_critique_text(goal, kind, title, prompt)
        else:
            text = _seed_v1_text(goal, kind, title)
        parts.append({
            "artifact_kind": kind,
            "title": title,
            "text": text,
        })
    prompt_text = "\n\n".join(item["text"] for item in parts)
    return json.dumps(
        {
            "prompt_text": prompt_text,
            "parts": parts,
            # warnings/assumptions — аддитивные поля схемы: парсер их читает
            # мягко, а новые версии генератора получают пустые списки.
            "warnings": [],
            "assumptions": [],
        },
        ensure_ascii=False,
    )


def _reflection_answer(prompt: str) -> str:
    """Ответ под GEPA InstructionProposalSignature (текст в ``` блоках)."""
    match = re.search(r"```[^\n]*\n?(.*?)```", prompt, re.DOTALL)
    current = match.group(1).strip() if match else ""
    if len(current) > 2000:
        current = current[:2000]
    improved = (
        (current + "\n\n" if current else "")
        + "Уточнение (mock): отвечай структурированно, по шагам и проверяй факты."
    ).strip()
    return "```\n" + improved + "\n```"


def _chat_answer_content(prompt: str) -> str:
    """Выбрать детерминированный ответ по виду запроса."""
    lower = prompt.lower()
    if "анализатор задач для студии промпт-инжиниринга" in lower:
        return _analyzer_answer(prompt)
    if _is_seed_prompt_request(prompt):
        return _seed_prompt_answer(prompt)
    if (
        "write a new instruction for the assistant" in lower
        or "provide the new instructions within" in lower
    ):
        return _reflection_answer(prompt)
    if "```" in prompt and "instruction" in lower:
        return _reflection_answer(prompt)
    return "Тестовый ответ локальной модели (mock): готово."


def _chat_payload(model: str, content: Any, prompt_chars: int) -> dict[str, Any]:
    prompt_tokens = max(1, prompt_chars // 4)
    if isinstance(content, list):
        text_len = sum(
            len(str(part.get("text") or ""))
            for part in content if isinstance(part, dict)
            and part.get("type") == "text"
        )
    else:
        text_len = len(str(content))
    completion_tokens = max(1, text_len // 4)
    return {
        "id": "chatcmpl-mock-" + str(completion_tokens),
        "object": "chat.completion",
        "created": 1700000000,
        "model": model or "mock-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": content},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        },
    }


def _extract_auth_token(headers) -> str:
    authorization = headers.get("Authorization") or ""
    text = str(authorization).strip()
    if text.lower().startswith("bearer "):
        return text[7:].strip()
    if text:
        return text
    return str(headers.get("x-api-key") or "").strip()


class MockOpenAIHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "MockOpenAI/1.1"

    # -- plumbing -----------------------------------------------------------

    def log_message(self, fmt: str, *args: Any) -> None:  # noqa: A003
        # Полностью глушим стандартный лог: он может содержать query-строку.
        return

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass
        self.close_connection = True

    def _error(self, status: int, message: str, err_type: str, code: str) -> None:
        self._send_json(status, {
            "error": {"message": message, "type": err_type, "param": None, "code": code}
        })

    def _path(self) -> str:
        return self.path.split("?", 1)[0].rstrip("/") or "/"

    def _auth(self) -> bool:
        token = _extract_auth_token(self.headers)
        if not token or token in REJECTED_KEYS:
            _bump("rejected_auth")
            # Сообщение НЕ содержит значение ключа.
            self._error(
                401,
                "Неверный или отсутствующий API-ключ (mock).",
                "invalid_request_error",
                "invalid_api_key",
            )
            return False
        return True

    # -- GET ----------------------------------------------------------------

    def do_GET(self) -> None:  # noqa: N802
        path = self._path()
        if path == "/__mock/stats":
            # Локальный отладочный снимок для E2E: сколько было chat-вызовов
            # и что именно спрашивали у «модели» (последние user messages).
            self._send_json(200, _mock_stats())
            return
        if path == "/health" or path == "/":
            self._send_json(200, {
                "ok": True,
                "service": "mock-openai",
                "host": DEFAULT_HOST,
                "stats": _health_stats(),
            })
            return
        if path.endswith("/models"):
            if not self._auth():
                return
            _bump("models_requests")
            self._send_json(200, _models_payload())
            return
        self._error(404, "Not found (mock openai).", "not_found", "not_found")

    # -- POST ---------------------------------------------------------------

    def do_POST(self) -> None:  # noqa: N802
        path = self._path()
        if path == "/__mock/reset":
            # Сброс счётчиков/логов/fail-once без перезапуска mock-сервера.
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > 0:
                    self.rfile.read(length)
            except Exception:
                pass
            _reset_stats()
            self._send_json(200, {"ok": True, "reset": True, "stats": _mock_stats()})
            return
        if not path.endswith("/chat/completions"):
            self._error(404, "Not found (mock openai).", "not_found", "not_found")
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw_body = self.rfile.read(length) if length > 0 else b""
        try:
            body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
            if not isinstance(body, dict):
                body = {}
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._error(400, "Некорректный JSON в запросе (mock).",
                        "invalid_request_error", "invalid_json")
            return

        if not self._auth():
            return

        _record_chat_call(body)

        prompt = _joined_prompt(body)

        # Опциональный сбой: первый вызов с маркером FAIL_ONCE_TEST получает
        # HTTP 500 (ошибка провайдера), повторный (например, resume шага
        # цепочки или retry) — обычный ответ до POST /__mock/reset.
        if FAIL_ONCE_MARKER in prompt:
            with _STATS_LOCK:
                already_failed = FAIL_ONCE_MARKER in _FAIL_ONCE_SEEN
                if not already_failed:
                    _FAIL_ONCE_SEEN.add(FAIL_ONCE_MARKER)
            if not already_failed:
                self._error(
                    500,
                    "Временная ошибка провайдера (mock FAIL_ONCE_TEST).",
                    "server_error",
                    "mock_fail_once",
                )
                return

        # Сбой генерации промпта «один раз, потом успех»: маркер ищется в
        # тексте ВСЕХ сообщений запроса (system/user) — в генерации промпта
        # он приходит внутри сырья пользователя. Счётчики и calls_log уже
        # учтены в _record_chat_call() выше (запись есть и для ответа 500).
        if PROMPT_FAIL_ONCE_MARKER in prompt:
            with _STATS_LOCK:
                prompt_failed_before = PROMPT_FAIL_ONCE_MARKER in _FAIL_ONCE_SEEN
                if not prompt_failed_before:
                    _FAIL_ONCE_SEEN.add(PROMPT_FAIL_ONCE_MARKER)
            if not prompt_failed_before:
                self._send_json(500, {
                    "error": {"message": "mock temporary failure"}
                })
                return

        delay = max(0.0, min(2.0, _CHAT_DELAY_SECONDS))
        if delay:
            time.sleep(delay)

        content: Any = _chat_answer_content(prompt)
        model = str(body.get("model") or "")
        # Регрессия живого Mistral GLM: content может быть СПИСКОМ чанков
        # thinking + text. Воспроизводим это в mock для zai-glm-5-3-flash,
        # чтобы локальные E2E ловили баг без реального провайдера.
        if model == "zai-glm-5-3-flash" and _is_seed_prompt_request(prompt):
            content = [
                {"type": "thinking", "thinking": [
                    {"type": "text", "text": "MOCK_LLM_THINKING_SHOULD_NOT_LEAK"}
                ]},
                {"type": "text", "text": content},
            ]
        payload = _chat_payload(model, content, len(prompt))
        self._send_json(200, payload)

    def do_OPTIONS(self) -> None:  # noqa: N802
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True


def serve(host: str, port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((host, port), MockOpenAIHandler)
    server.daemon_threads = True
    return server


def main(argv: Optional[list[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        description="Локальный OpenAI-совместимый mock-сервер (только 127.0.0.1).",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"порт (по умолчанию {DEFAULT_PORT}; 0 — свободный)")
    parser.add_argument("--delay-ms", type=int, default=DEFAULT_DELAY_MS,
                        help="задержка ответа /chat/completions в мс (для UI 150–250)")
    parser.add_argument("--quiet", action="store_true",
                        help="не печатать строку о запросах в stderr")
    args = parser.parse_args(argv)

    port = int(args.port)
    if not 0 <= port <= 65535:
        print("Ошибка: порт должен быть в диапазоне 0–65535.", file=sys.stderr)
        return 2

    global _CHAT_DELAY_SECONDS
    _CHAT_DELAY_SECONDS = max(0, int(args.delay_ms)) / 1000.0

    try:
        server = serve(DEFAULT_HOST, port)
    except OSError as exc:
        print(f"Ошибка: не удалось занять 127.0.0.1:{port}: {exc}", file=sys.stderr)
        return 1

    actual_port = int(server.server_address[1])

    stop_event = threading.Event()

    def _shutdown(signum=None, frame=None):  # noqa: ANN001
        stop_event.set()
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (getattr(signal, "SIGINT", None), getattr(signal, "SIGTERM", None)):
        if sig is not None:
            try:
                signal.signal(sig, _shutdown)
            except (ValueError, OSError):
                pass

    # Строка готовности для родительского процесса/Smoke-проверок.
    print(f"MOCK_OPENAI_READY http://{DEFAULT_HOST}:{actual_port}", flush=True)
    if not args.quiet:
        print(
            f"[mock-openai] 127.0.0.1:{actual_port} delay={int(args.delay_ms)}ms "
            f"models={len(_models_payload().get('data') or [])} "
            f"(auth: any key except 'wrong-key')",
            file=sys.stderr,
            flush=True,
        )
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            server.server_close()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
