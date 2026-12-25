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

``POST <любой путь, оканчивающийся на /chat/completions>``:
    Детерминированный ответ под реальные парсеры приложения:
      * генератор исходных промптов (``PromptGenerator`` method="provider") —
        СТРОГИЙ JSON ``{"prompt_text", "parts", "warnings", "assumptions"}``:
          - для обычной генерации — содержательный промпт с уникальной фразой
            из запроса пользователя, блоками Цель/Роль/Шаги/Формат и маркером
            ``MOCK_LLM_TAILORED_PROMPT``;
          - для УЛУЧШЕНИЯ (в messages уже есть текст предыдущего промпта с
            маркером ``MOCK_LLM_TAILORED_PROMPT``/``MOCK_LLM_IMPROVED_V2`` либо
            запрос явно просит улучшить) — другой, улучшенный вариант с
            маркером ``MOCK_LLM_IMPROVED_V2`` (E2E отличает v2 от v1);
      * анализатор задачи (``ProviderTaskAnalyzer``) — строгий JSON по схеме;
      * рефлексия GEPA (``InstructionProposalSignature``) — улучшенная
        инструкция в обрамлении ```...```;
      * всё остальное — короткий детерминированный текст.
    Задержка ответа по умолчанию 150 мс (``--delay-ms``, для UI 150–250 мс),
    чтобы в интерфейсе было видно состояние загрузки.

``GET /health``:
    ``{"ok": true, "service": "mock-openai", "stats": {...}}`` — для ожидания
    готовности в тестах.

``GET /__mock/stats``:
    ``{"chat_calls": N, "last_user_messages": [...]}`` — счётчик ВСЕХ вызовов
    /chat/completions и последние user messages (доказательство для E2E, что
    промпт реально генерировала «модель», а не офлайн-шаблон). Отладочный
    локальный endpoint, без авторизации и без секретов.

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

#: Сколько последних user messages храним для /__mock/stats и их лимит длины.
_MAX_LAST_USER_MESSAGES = 12
_MAX_USER_MESSAGE_CHARS = 4000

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
}


def _bump(counter: str) -> None:
    with _STATS_LOCK:
        _STATS[counter] = int(_STATS.get(counter, 0)) + 1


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
            "last_user_messages": list(_STATS.get("last_user_messages") or []),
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


def _record_chat_call(body: dict[str, Any]) -> None:
    """Учесть вызов /chat/completions: счётчик + последние user messages."""
    messages = _user_messages(body)
    with _STATS_LOCK:
        _STATS["chat_requests"] = int(_STATS.get("chat_requests", 0)) + 1
        _STATS["chat_calls"] = int(_STATS.get("chat_calls", 0)) + 1
        if messages:
            bucket = list(_STATS.get("last_user_messages") or [])
            bucket.extend(messages)
            _STATS["last_user_messages"] = bucket[-_MAX_LAST_USER_MESSAGES:]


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


def _is_improve_request(prompt: str) -> bool:
    """Запрос на УЛУЧШЕНИЕ промпта (v2) vs первичная генерация (v1).

    Признаки: в messages уже есть текст предыдущего промпта (маркеры v1/v2)
    или в начале запроса явно просят улучшить/доработать промпт.
    """
    if MOCK_IMPROVED_MARKER in prompt or MOCK_TAILORED_MARKER in prompt:
        return True
    lower = prompt.lower()
    # Явные маркеры секции улучшения из мета-промпта (не путать с фразой
    # «без доработки» в обычном запросе генерации).
    if any(marker in lower for marker in (
        "улучши текущий промпт",
        "текущий промпт:",
        "предыдущий промпт:",
        "базовый промпт:",
        "improve the following prompt",
        "current prompt:",
    )):
        return True
    head = prompt[:220].lower().lstrip()
    if head.startswith(("улучш", "доработай", "improve", "enhance", "make it better")):
        return "prompt_text" in lower or "промпт" in head
    return False


def _is_seed_prompt_request(prompt: str) -> bool:
    """Похож ли запрос на генерацию/улучшение исходного промпта (JSON-схема)."""
    if MOCK_TAILORED_MARKER in prompt or MOCK_IMPROVED_MARKER in prompt:
        return True
    lower = prompt.lower()
    if "prompt_text" in lower:
        return True
    return (
        "генератор исходных" in lower
        or "seed-промпт" in lower
        or "seed промпт" in lower
    )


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
    """Содержательный модельный промпт v1 (не шаблонная болванка)."""
    return (
        f"{MOCK_TAILORED_MARKER} · v1 (mock-модель, {kind})\n"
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
    """Ответ под PromptGenerator(method="provider") — строгий JSON."""
    goal = _extract_goal(prompt)
    improve = _is_improve_request(prompt)
    pairs = _kind_pairs(prompt)
    parts: list[dict[str, str]] = []
    for kind, title in pairs:
        text = (
            _seed_v2_text(goal, kind, title)
            if improve
            else _seed_v1_text(goal, kind, title)
        )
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

        delay = max(0.0, min(2.0, _CHAT_DELAY_SECONDS))
        if delay:
            time.sleep(delay)

        prompt = _joined_prompt(body)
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
            f"models=5 (auth: any key except 'wrong-key')",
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
