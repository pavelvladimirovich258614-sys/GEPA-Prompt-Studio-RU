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
      * анализатор задачи (``ProviderTaskAnalyzer``) — строгий JSON по схеме;
      * генератор seed-промптов (``PromptGenerator`` method="provider") —
        строгий JSON ``{"prompt_text", "parts", "warnings"}``;
      * рефлексия GEPA (``InstructionProposalSignature``) — улучшенная
        инструкция в обрамлении ```...```;
      * всё остальное — короткий детерминированный текст.
    Задержка по умолчанию 150 мс (``--delay-ms``), чтобы в UI было видно
    состояние загрузки.

``GET /health``:
    ``{"ok": true, ...счётчики}`` — для ожидания готовности в тестах.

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

#: Задержка ответа на /chat/completions (мс), задаётся из main().
_CHAT_DELAY_SECONDS = DEFAULT_DELAY_MS / 1000.0

#: Простые счётчики для /health (диагностика smoke-проверок).
_STATS_LOCK = threading.Lock()
_STATS = {"models_requests": 0, "chat_requests": 0, "rejected_auth": 0}


def _bump(counter: str) -> None:
    with _STATS_LOCK:
        _STATS[counter] = int(_STATS.get(counter, 0)) + 1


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


def _seed_prompt_answer(prompt: str) -> str:
    """Ответ под PromptGenerator(method="provider") — строгий JSON."""
    kinds_line = ""
    match = re.search(r"Запрошенные виды артефактов:\s*(.+)", prompt)
    if match:
        kinds_line = match.group(1)
    pairs = re.findall(r"([A-Za-z_][A-Za-z0-9_]*)\s*\(([^)]+)\)", kinds_line)
    goal = ""
    goal_match = re.search(r"Цель:\s*(.+)", prompt)
    if goal_match:
        goal = goal_match.group(1).strip()
    if not goal or goal.lower().startswith("не указано"):
        req_match = re.search(r"Исходный запрос пользователя:\s*(.+)", prompt)
        goal = req_match.group(1).strip() if req_match else "по запросу пользователя"
    goal = goal[:300]

    parts: list[dict[str, str]] = []
    for kind, title in pairs:
        text = (
            "Ты — ассистент, который выполняет задачу пользователя.\n"
            f"Задача: {goal}.\n"
            "Действуй по шагам, опирайся только на данные пользователя и не "
            "выдумывай отсутствующие сведения."
        )
        parts.append({
            "artifact_kind": kind.strip(),
            "title": title.strip(),
            "text": text,
        })
    if not parts:
        parts = [{
            "artifact_kind": "text_prompt",
            "title": "Текстовый промпт",
            "text": (
                "Ты — ассистент. Выполни задачу пользователя аккуратно и по шагам.\n"
                f"Задача: {goal}."
            ),
        }]
    prompt_text = "\n\n".join(item["text"] for item in parts)
    return json.dumps(
        {"prompt_text": prompt_text, "parts": parts, "warnings": []},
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
    if "генератор исходных (seed) промптов" in lower:
        return _seed_prompt_answer(prompt)
    if (
        "write a new instruction for the assistant" in lower
        or "provide the new instructions within" in lower
    ):
        return _reflection_answer(prompt)
    if "```" in prompt and "instruction" in lower:
        return _reflection_answer(prompt)
    return "Тестовый ответ локальной модели (mock): готово."


def _chat_payload(model: str, content: str, prompt_chars: int) -> dict[str, Any]:
    prompt_tokens = max(1, prompt_chars // 4)
    completion_tokens = max(1, len(content) // 4)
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
    server_version = "MockOpenAI/1.0"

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
        if path == "/health" or path == "/":
            with _STATS_LOCK:
                stats = dict(_STATS)
            self._send_json(200, {
                "ok": True,
                "service": "mock-openai",
                "host": DEFAULT_HOST,
                "stats": stats,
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

        delay = max(0.0, min(2.0, _CHAT_DELAY_SECONDS))
        if delay:
            time.sleep(delay)

        prompt = _joined_prompt(body)
        content = _chat_answer_content(prompt)
        model = str(body.get("model") or "")
        payload = _chat_payload(model, content, len(prompt))
        _bump("chat_requests")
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
                        help="задержка ответа /chat/completions в мс (100–200 для UI)")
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
