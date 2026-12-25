#!/usr/bin/env python
"""AI-UX E2E: строгий model-first поток «сырьё → промпт через ИИ-модель».

Что проверяет (Playwright Python sync API, реальный Chrome → fallback Edge)
---------------------------------------------------------------------------
Скрипт поднимает:
  1) ``scripts/e2e/mock_openai.py`` на свободном порту 127.0.0.1
     (детерминированная «модель»: v1 — ``MOCK_LLM_TAILORED_PROMPT``,
     улучшение — ``MOCK_LLM_IMPROVED_V2``; ``GET /__mock/stats``);
  2) локальный GEPA Studio (``python -m gepa_studio.app``) на своём порту с
     ВРЕМЕННЫМ ``--data-dir`` под ``.bb/tmp/fleet-ai/`` и флагами
     ``--enable-live --secret-store file``. Реальные ключи не используются:
     в API уходит только тестовый ``test-secret-key-123`` (локальный mock).

Сценарии (``--smoke`` — только smoke без браузера; полный прогон — после
интеграции model-first UI координатором):
  SMOKE-* : mock /health, /v1/models (реальный парсер), seed-JSON с маркером и
            уникальной фразой «вишнёвый раф», improve-JSON с
            ``MOCK_LLM_IMPROVED_V2``, анализатор/рефлексия, wrong-key → 401 без
            эха ключа, ``/__mock/stats`` (chat_calls, last_user_messages),
            студия /api/state, /api/connections/test → 5 моделей, сквозная
            генерация через API (provider → mock → prompt_text с маркером,
            версия source=model), новый дефолт model-first (F1), уборка
            подключения.
  S1 : сырьё → сразу ИИ без анкеты: один клик, результат на том же экране,
       маркер ``MOCK_LLM_TAILORED_PROMPT``, нет «Вопрос 1 из»/«Обязательный»/
       «Сгенерирован шаблонным генератором», chat_calls вырос, версия — модель.
  S2 : неизвестная цена: ``price-required-card``, ввод 0.5/1.5, ненулевая
       оценка, ``save-price-and-run``, цена сохранена в бэкенде, chat_calls
       вырос, промпт с маркером, бейдж «Цена не указана» у модели исчез.
  S3 : «Улучшить» через ИИ: v2 с ``MOCK_LLM_IMPROVED_V2``, chat_calls вырос,
       версий +1, v1 доступна, возврат v2; diff-строки (если diff есть).
  S4 : видимость модели: ``active-model-badge``/``.model-indicator`` на
       вкладках, селектор модели виден и выбрана основная, смена селекта →
       генерация с её model_id (по телу POST/бейджу/версии), чипсы примеров
       подставляют текст в поле и его можно править.
  S5 : подсказки «?»: ≥20 уникальных ``.help-tip`` с текстом ≥35 символов,
       hover → ``[role="tooltip"]`` внутри viewport без обрезки, mouseleave
       закрывает, focus+Escape, 380×844 tap/клик вне, без горизонтального
       скролла; ``<details class="section-guide">`` без ``open``, ≥2 пунктов,
       клик раскрывает (≥6 гайдов, в каждой ключевой секции).
  S6 : чистота: все запросы только на 127.0.0.1 (внешних нет), localStorage/
       sessionStorage пусты, тестовый ключ не в DOM, 0 pageerror; скриншоты
       dark/light/system-dark 1280/380 с префиксом ``ai-ux-``.

Временные файлы — только ``.bb/tmp/fleet-ai/ai_ux_<hex>/``. Скриншоты —
в ``docs/assets/screenshots/`` (или ``--screenshots-dir``). Все дочерние
процессы (mock, студия, браузер) гасятся в ``finally``.

Запуск::

    ./.venv/Scripts/python.exe scripts/e2e/test_ai_ux.py --smoke
    ./.venv/Scripts/python.exe scripts/e2e/test_ai_ux.py              # smoke + UI
    ./.venv/Scripts/python.exe scripts/e2e/test_ai_ux.py --strict-ui  # SKIP → FAIL
    ./.venv/Scripts/python.exe scripts/e2e/test_ai_ux.py --only S1,S3
    ./.venv/Scripts/python.exe scripts/e2e/test_ai_ux.py --headed --keep-tmp

До интеграции model-first UI сценарии S1–S5 честно SKIP-аются (нет видимого
селектора модели на экране «Новый промпт» / нет ``.help-tip``); с
``--strict-ui`` они становятся FAIL. S6 (чистота) выполняется на любом UI.

Playwright Python в ``.venv`` проекта сейчас не установлен — скрипт сам
подхватывает глобальный ``site-packages`` с ``playwright`` (например
``D:\\Python312\\Lib\\site-packages``) или путь из ``GEPA_PLAYWRIGHT_SITE``.
Если пакет не найден — UI честно SKIP (``--strict-ui`` → FAIL).
"""

from __future__ import annotations

import argparse
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[2]
MOCK_SCRIPT = Path(__file__).resolve().parent / "mock_openai.py"
TMP_ROOT = ROOT / ".bb" / "tmp" / "fleet-ai"
DEFAULT_SCREENSHOTS = ROOT / "docs" / "assets" / "screenshots"

TEST_KEY = "test-secret-key-123"
TASK_TEXT = "Нужен пост для кофейни КапучиноСити про вишнёвый раф со скидкой 15%"
UNIQUE_PHRASE = "вишнёвый раф"
MOCK_TAILORED_MARKER = "MOCK_LLM_TAILORED_PROMPT"
MOCK_IMPROVED_MARKER = "MOCK_LLM_IMPROVED_V2"
MOCK_THINKING_MARKER = "MOCK_LLM_THINKING_SHOULD_NOT_LEAK"
MODEL_PRICED = "priced-model-1"
MODEL_ZAI = "zai-glm-5-3-flash"
MODEL_CODESTRAL = "codestral-2508"
EXPECTED_MODELS = (
    "codestral-2508",
    "zai-glm-5-3-flash",
    "glm-vision-test",
    "whisper-audio-test",
    "priced-model-1",
)

#: Сценарии S1–S5 требуют интегрированного model-first UI.
NEW_UI_SCENARIOS = ("S1", "S2", "S3", "S4", "S5")

# ---------------------------------------------------------------------------
# Отчёт
# ---------------------------------------------------------------------------

RECORDS: list[dict[str, str]] = []
STRICT_UI = False
_PLAYWRIGHT_IMPORT_ERROR = ""


def record(rid: str, name: str, status: str, message: str = "") -> None:
    RECORDS.append({"id": rid, "name": name, "status": status, "message": message})
    print(f"[{status}] {rid} {name}" + (f" — {message}" if message else ""), flush=True)


def check(rid: str, name: str, condition: bool, message: str = "") -> bool:
    record(rid, name, "PASS" if condition else "FAIL", message)
    return bool(condition)


def skip_or_fail(rid: str, name: str, message: str) -> None:
    if STRICT_UI:
        record(rid, name, "FAIL", message + " [strict-ui: должно работать после интеграции]")
    else:
        record(rid, name, "SKIP", message + " [ждёт интеграции UI; strict-ui превратит в FAIL]")


def finish(rid: str, name: str, problems: list[str], ok_note: str) -> None:
    if problems:
        record(rid, name, "FAIL", "; ".join(problems)[:1500])
    else:
        record(rid, name, "PASS", ok_note)


# ---------------------------------------------------------------------------
# HTTP (stdlib): без внешних зависимостей
# ---------------------------------------------------------------------------

def http_request(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[dict] = None,
    headers: Optional[dict[str, str]] = None,
    timeout: float = 15.0,
) -> tuple[int, str]:
    hdrs = {"Accept": "application/json, text/html;q=0.9, */*;q=0.5"}
    if headers:
        hdrs.update(headers)
    data: Optional[bytes] = None
    if payload is not None:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        hdrs["Content-Type"] = "application/json; charset=utf-8"
    req = urllib.request.Request(url, data=data, method=method, headers=hdrs)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return int(exc.code), exc.read().decode("utf-8", "replace")


def http_json(
    url: str,
    *,
    method: str = "GET",
    payload: Optional[dict] = None,
    headers: Optional[dict[str, str]] = None,
    timeout: float = 15.0,
) -> tuple[int, Any]:
    status, text = http_request(
        url, method=method, payload=payload, headers=headers, timeout=timeout
    )
    try:
        return status, json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return status, {"raw": text}


def app_headers() -> dict[str, str]:
    """Заголовок локального API студии для изменяющих запросов."""
    return {"X-Studio-Request": "1"}


def mock_stats(mock_url: str) -> dict[str, Any]:
    st, body = http_json(mock_url + "/__mock/stats", timeout=5)
    if st != 200 or not isinstance(body, dict):
        return {"chat_calls": 0, "last_user_messages": []}
    return {
        "chat_calls": int(body.get("chat_calls") or 0),
        "last_user_messages": list(body.get("last_user_messages") or []),
    }


# ---------------------------------------------------------------------------
# Процессы / порты
# ---------------------------------------------------------------------------

def free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def port_open(port: int, host: str = "127.0.0.1") -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.settimeout(0.4)
        return sock.connect_ex((host, port)) == 0


def wait_until(predicate, timeout: float, interval: float = 0.15) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if predicate():
                return True
        except Exception:
            pass
        time.sleep(interval)
    return False


def terminate(proc: Optional[subprocess.Popen]) -> None:
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
    except Exception:
        pass
    try:
        proc.wait(timeout=8)
    except subprocess.TimeoutExpired:
        try:
            proc.kill()
            proc.wait(timeout=5)
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Подготовка подключения через API (mock как провайдер)
# ---------------------------------------------------------------------------

def connection_payload(mock_base: str, *, name: str = "Mock E2E (ai-ux)") -> dict[str, Any]:
    return {
        "name": name,
        "base_url": mock_base,
        "provider": "custom",
        "auth_type": "bearer",
        "default_model": MODEL_PRICED,
        "primary_model_id": MODEL_PRICED,
        "api_key": TEST_KEY,
        "models": [
            {
                "model_id": MODEL_PRICED,
                "context_window": 64000,
                "price_input_per_1m": 0.5,
                "price_output_per_1m": 1.5,
                "capabilities": ["text"],
                "metadata": {},
            },
            {
                "model_id": MODEL_ZAI,
                "context_window": 1048576,
                "price_input_per_1m": None,
                "price_output_per_1m": None,
                "capabilities": ["text"],
                "metadata": {},
            },
            {
                "model_id": MODEL_CODESTRAL,
                "context_window": 256000,
                "price_input_per_1m": None,
                "price_output_per_1m": None,
                "capabilities": ["text"],
                "metadata": {},
            },
        ],
    }


def create_connection(app_url: str, mock_base: str, *, name: str) -> tuple[int, Any]:
    return http_json(
        app_url + "/api/connections/save",
        method="POST",
        payload=connection_payload(mock_base, name=name),
        headers=app_headers(),
        timeout=30,
    )


def delete_connection(app_url: str, conn_id: str) -> tuple[int, Any]:
    return http_json(
        app_url + "/api/connections/" + urllib.parse.quote(conn_id, safe=""),
        method="DELETE",
        headers=app_headers(),
        timeout=15,
    )


def single_connection_id(app_url: str) -> Optional[str]:
    st, body = http_json(app_url + "/api/connections", timeout=10)
    if st != 200 or not isinstance(body, dict):
        return None
    conns = body.get("connections") or []
    if len(conns) == 1:
        return conns[0].get("id")
    for conn in conns:
        url = str(conn.get("base_url") or "")
        if "127.0.0.1" in url:
            return conn.get("id")
    return None


def model_entry(app_url: str, conn_id: Optional[str], model_id: str) -> Optional[dict]:
    if not conn_id:
        return None
    st, body = http_json(
        app_url + "/api/models?connection_id=" + urllib.parse.quote(conn_id, safe=""),
        timeout=10,
    )
    if st != 200 or not isinstance(body, dict):
        return None
    for item in body.get("models") or []:
        if item.get("model_id") == model_id:
            return item
    return None


# ---------------------------------------------------------------------------
# Smoke (без браузера)
# ---------------------------------------------------------------------------

def run_smoke(mock_url: str, mock_base: str, app_url: str) -> None:
    auth = {"Authorization": f"Bearer {TEST_KEY}"}
    hdrs = app_headers()

    # ---- SMOKE-1: mock жив -------------------------------------------------
    st, health = http_json(mock_url + "/health", timeout=5)
    check(
        "SMOKE-1", "mock-сервер отвечает /health",
        st == 200 and isinstance(health, dict) and health.get("ok") is True,
        f"status={st}",
    )
    if st != 200:
        return

    # ---- SMOKE-2: /v1/models реальным парсером -----------------------------
    st, raw = http_request(mock_url + "/v1/models", headers=auth, timeout=5)
    parsed_ok = False
    parse_note = ""
    if st == 200:
        try:
            body = json.loads(raw)
            data = body.get("data") or []
            first_id = data[0].get("id") if data else None
            src_dir = str(ROOT / "src")
            if src_dir not in sys.path:
                sys.path.insert(0, src_dir)
            from gepa_studio.providers.openai_compatible import (  # noqa: PLC0415
                normalize_model_details,
            )
            details = {d["model_id"]: d for d in normalize_model_details(data)}
            problems: list[str] = []
            if first_id != MODEL_CODESTRAL:
                problems.append(f"первая модель: {first_id}")
            if set(details) != set(EXPECTED_MODELS):
                problems.append(f"состав моделей: {sorted(details)}")
            cod = details.get(MODEL_CODESTRAL, {})
            if cod.get("context_window") != 256000:
                problems.append(f"codestral context={cod.get('context_window')}")
            if cod.get("price_input_per_1m") is not None:
                problems.append("у codestral не должно быть цены")
            zai = details.get(MODEL_ZAI, {})
            if zai.get("context_window") != 1048576:
                problems.append(f"zai context={zai.get('context_window')}")
            if zai.get("price_input_per_1m") is not None or zai.get("price_output_per_1m") is not None:
                problems.append("у zai не должно быть цены (фикстура)")
            vis = details.get("glm-vision-test", {})
            if not ({"vision", "input:image"} & set(vis.get("capabilities") or [])):
                problems.append(f"vision не определяется: {vis.get('capabilities')}")
            aud = details.get("whisper-audio-test", {})
            if not ({"audio", "input:audio"} & set(aud.get("capabilities") or [])):
                problems.append(f"audio не определяется: {aud.get('capabilities')}")
            pr = details.get(MODEL_PRICED, {})
            if (pr.get("price_input_per_1m"), pr.get("price_output_per_1m")) != (0.5, 1.5):
                problems.append(
                    f"цена priced-model-1: {pr.get('price_input_per_1m')}/{pr.get('price_output_per_1m')}"
                )
            if pr.get("context_window") != 64000:
                problems.append(f"priced-model-1 context={pr.get('context_window')}")
            parsed_ok = not problems
            parse_note = "; ".join(problems) or "5 моделей: контекст, цены, vision, audio, порядок"
        except Exception as exc:  # noqa: BLE001
            parse_note = f"{type(exc).__name__}: {exc}"
    else:
        parse_note = f"/v1/models → HTTP {st}"
    check("SMOKE-2", "mock /v1/models парсится реальным normalize_model_details", parsed_ok, parse_note)

    # ---- SMOKE-3: seed-генерация через mock --------------------------------
    seed_meta = (
        "Ты — генератор исходных (seed) промптов для русскоязычной студии промптов.\n"
        "Верни СТРОГО JSON-объект по схеме: "
        '{"prompt_text": "строка", "parts": [{"artifact_kind": "строка", '
        '"title": "строка", "text": "строка"}], "warnings": ["строка"]}\n'
        "Запрошенные виды артефактов: text_prompt (Текстовый промпт)\n"
        f"Исходный запрос пользователя: {TASK_TEXT}\n"
        "Цель: не указано\nАудитория: не указано\n"
    )
    st, body = http_json(
        mock_url + "/v1/chat/completions",
        method="POST",
        payload={"model": MODEL_PRICED, "messages": [{"role": "user", "content": seed_meta}]},
        headers=auth,
        timeout=10,
    )
    v1_ok = False
    v1_note = ""
    v1_prompt_text = ""
    try:
        content = body["choices"][0]["message"]["content"] if st == 200 else ""
        parsed = json.loads(content)
        v1_prompt_text = str(parsed.get("prompt_text") or "")
        parts = parsed.get("parts")
        problems = []
        if not v1_prompt_text:
            problems.append("пустой prompt_text")
        if not isinstance(parts, list) or not parts:
            problems.append("нет parts")
        elif not all(
            isinstance(p, dict) and p.get("artifact_kind") and p.get("title") and p.get("text")
            for p in parts
        ):
            problems.append("parts не по схеме")
        if MOCK_TAILORED_MARKER not in v1_prompt_text:
            problems.append("нет MOCK_LLM_TAILORED_PROMPT")
        if MOCK_IMPROVED_MARKER in v1_prompt_text:
            problems.append("v1 содержит маркер улучшенной версии")
        if UNIQUE_PHRASE not in v1_prompt_text:
            problems.append(f"нет уникальной фразы «{UNIQUE_PHRASE}»")
        for block in ("Цель:", "Роль:", "Шаги:", "Формат:"):
            if block not in v1_prompt_text:
                problems.append(f"нет блока {block}")
        v1_ok = not problems
        v1_note = "; ".join(problems) or "JSON prompt_text/parts; маркер v1; фраза запроса; Цель/Роль/Шаги/Формат"
    except Exception as exc:  # noqa: BLE001
        v1_note = f"status={st}; {type(exc).__name__}: {exc}"
    check("SMOKE-3", "mock: seed-генерация — валидный JSON с MOCK_LLM_TAILORED_PROMPT и фразой запроса", v1_ok, v1_note)

    # ---- SMOKE-4: улучшение (v2) через mock ---------------------------------
    v2_ok = False
    v2_note = ""
    if v1_prompt_text:
        improve_meta = (
            seed_meta
            + "\nУлучши этот промпт, сохранив смысл и добавив точности.\n"
            + "Предыдущий промпт:\n" + v1_prompt_text + "\n"
        )
        st, body = http_json(
            mock_url + "/v1/chat/completions",
            method="POST",
            payload={"model": MODEL_PRICED, "messages": [{"role": "user", "content": improve_meta}]},
            headers=auth,
            timeout=10,
        )
        try:
            content = body["choices"][0]["message"]["content"] if st == 200 else ""
            parsed = json.loads(content)
            v2_prompt_text = str(parsed.get("prompt_text") or "")
            problems = []
            if MOCK_IMPROVED_MARKER not in v2_prompt_text:
                problems.append("нет MOCK_LLM_IMPROVED_V2")
            if UNIQUE_PHRASE not in v2_prompt_text:
                problems.append(f"нет «{UNIQUE_PHRASE}»")
            if v2_prompt_text == v1_prompt_text:
                problems.append("v2 совпадает с v1")
            if not isinstance(parsed.get("parts"), list) or not parsed["parts"]:
                problems.append("нет parts")
            v2_ok = not problems
            v2_note = "; ".join(problems) or "JSON; MOCK_LLM_IMPROVED_V2; фраза сохранена; отличается от v1"
        except Exception as exc:  # noqa: BLE001
            v2_note = f"status={st}; {type(exc).__name__}: {exc}"
    else:
        v2_note = "v1 не получен — нечего улучшать"
    check("SMOKE-4", "mock: запрос улучшения возвращает v2 с MOCK_LLM_IMPROVED_V2", v2_ok, v2_note)

    # ---- SMOKE-13: chunked content (thinking+text) как у Mistral GLM --------
    chunk_ok = False
    chunk_note = ""
    try:
        st, body = http_json(
            mock_url + "/v1/chat/completions",
            method="POST",
            payload={"model": MODEL_ZAI, "messages": [{"role": "user", "content": seed_meta}]},
            headers=auth, timeout=10,
        )
        raw_content = body["choices"][0]["message"]["content"] if st == 200 else None
        if isinstance(raw_content, list):
            has_thinking = any(
                isinstance(p, dict) and p.get("type") == "thinking" for p in raw_content
            )
            text_chunks = [
                p.get("text", "") for p in raw_content
                if isinstance(p, dict) and p.get("type") == "text"
            ]
            joined = "".join(str(t) for t in text_chunks)
            chunk_ok = (
                st == 200 and has_thinking and MOCK_TAILORED_MARKER in joined
                and UNIQUE_PHRASE in joined and MOCK_THINKING_MARKER not in joined
            )
            chunk_note = f"status={st}; list chunks={len(raw_content)}; thinking={has_thinking}; text_has_marker={MOCK_TAILORED_MARKER in joined}"
        else:
            chunk_note = f"status={st}; content_type={type(raw_content).__name__} (ожидался list)"
    except Exception as exc:  # noqa: BLE001
        chunk_note = f"{type(exc).__name__}: {exc}"
    check("SMOKE-13", "mock: zai-glm-5-3-flash seed отдаёт chunked content (thinking+text)", chunk_ok, chunk_note)

    # ---- SMOKE-5: анализатор и рефлексия GEPA ------------------------------
    az_ok = False
    rf_ok = False
    try:
        st, body = http_json(
            mock_url + "/v1/chat/completions",
            method="POST",
            payload={
                "model": MODEL_ZAI,
                "messages": [{
                    "role": "user",
                    "content": (
                        "Ты — анализатор задач для студии промпт-инжиниринга.\n"
                        "Запрос пользователя:\nНужен промпт для поста в Telegram про кофе."
                    ),
                }],
            },
            headers=auth, timeout=10,
        )
        parsed = json.loads(body["choices"][0]["message"]["content"])
        az_ok = "goal" in parsed and "audience" in parsed and "output_format" in parsed
        st, body = http_json(
            mock_url + "/v1/chat/completions",
            method="POST",
            payload={
                "model": MODEL_ZAI,
                "messages": [{
                    "role": "user",
                    "content": (
                        "Your task is to write a new instruction for the assistant.\n"
                        "```\nСтарый промпт\n```\n"
                        "Provide the new instructions within ``` blocks."
                    ),
                }],
            },
            headers=auth, timeout=10,
        )
        content = body["choices"][0]["message"]["content"]
        rf_ok = "```" in content and "Старый промпт" in content
    except Exception:  # noqa: BLE001
        pass
    check("SMOKE-5", "mock: анализатор (JSON) и рефлексия GEPA (```) отвечают по схеме", az_ok and rf_ok,
          f"analyzer={az_ok}; reflection={rf_ok}")

    # ---- SMOKE-6: авторизация mock ------------------------------------------
    st1, text1 = http_request(
        mock_url + "/v1/models",
        headers={"Authorization": "Bearer wrong-key"},
        timeout=5,
    )
    st2, text2 = http_request(mock_url + "/v1/models", timeout=5)
    check(
        "SMOKE-6", "mock отклоняет wrong-key и пустой ключ (401) без эха ключа",
        st1 == 401 and "wrong-key" not in text1 and st2 == 401 and "wrong-key" not in text2,
        f"wrong-key→{st1}; no-key→{st2}",
    )

    # ---- SMOKE-7: /__mock/stats --------------------------------------------
    stats = mock_stats(mock_url)
    last_msgs = stats["last_user_messages"]
    check(
        "SMOKE-7", "GET /__mock/stats: chat_calls≥3, last_user_messages содержат «вишнёвый раф» и seed-запрос",
        stats["chat_calls"] >= 3
        and any(UNIQUE_PHRASE in m for m in last_msgs)
        and any("generator" in m.lower() or "промпт" in m.lower() for m in last_msgs),
        f"chat_calls={stats['chat_calls']}; messages={len(last_msgs)}",
    )

    # ---- SMOKE-8: студия стартует ------------------------------------------
    st, html = http_request(app_url + "/", timeout=10)
    st_state, state = http_json(app_url + "/api/state", timeout=10)
    state_ok = (
        st_state == 200
        and isinstance(state, dict)
        and state.get("app") == "GEPA-Prompt-Studio-RU"
        and state.get("live_calls_enabled") is True
        and state.get("demo_mode") is False
    )
    check(
        "SMOKE-8", "GEPA Studio стартует: / и /api/state доступны (live включён, demo выключен)",
        st == 200 and "<html" in html.lower() and state_ok,
        f"/ → {st}; /api/state → {st_state}",
    )

    # ---- SMOKE-9: /api/connections/test → 5 моделей ------------------------
    st, body = http_json(
        app_url + "/api/connections/test",
        method="POST",
        payload={
            "base_url": mock_base,
            "api_key": TEST_KEY,
            "provider": "custom",
            "auth_type": "bearer",
        },
        headers=hdrs,
        timeout=20,
    )
    text = json.dumps(body, ensure_ascii=False)
    ok9 = False
    note9 = f"status={st}"
    if st == 200 and isinstance(body, dict) and body.get("ok") is True:
        ids = {m.get("model_id") for m in (body.get("models") or [])}
        problems = []
        if ids != set(EXPECTED_MODELS):
            problems.append(f"models={sorted(ids)}")
        if TEST_KEY in text:
            problems.append("ключ найден в ответе API")
        ok9 = not problems
        note9 = "; ".join(problems) or "5 моделей; ключ не в ответе"
    else:
        note9 = f"status={st}; {text[:160]}"
    check("SMOKE-9", "GEPA Studio → mock: /api/connections/test находит 5 моделей без утечки ключа", ok9, note9)

    # ---- SMOKE-10..12: сквозная генерация через API ------------------------
    _smoke_api_generation(app_url, mock_url, mock_base)


def _find_model_id(body: Any) -> Optional[str]:
    """Рекурсивно найти model_id в теле запроса (selection/плоский контракт)."""
    if isinstance(body, dict):
        if isinstance(body.get("model_id"), str) and body["model_id"]:
            return body["model_id"]
        for value in body.values():
            found = _find_model_id(value)
            if found:
                return found
    elif isinstance(body, list):
        for item in body:
            found = _find_model_id(item)
            if found:
                return found
    return None


def _smoke_api_generation(app_url: str, mock_url: str, mock_base: str) -> None:
    """Сквозная проверка «студия → mock → prompt_text» через API + новый дефолт."""
    hdrs = app_headers()
    created_conn: Optional[str] = None
    problems: list[str] = []
    note = ""
    try:
        calls_before = mock_stats(mock_url)["chat_calls"]
        st, saved = create_connection(app_url, mock_base, name="Mock E2E smoke (temp)")
        conn_id = None
        if st == 200 and isinstance(saved, dict):
            conn_id = (saved.get("connection") or {}).get("id")
            created_conn = conn_id
        if not conn_id:
            check("SMOKE-10", "API: сквозная provider-генерация (студия → mock → промпт)",
                  False, f"/api/connections/save → {st}: {json.dumps(saved, ensure_ascii=False)[:200]}")
            return

        st, task = http_json(
            app_url + "/api/tasks",
            method="POST",
            payload={"raw_request": TASK_TEXT, "analysis_kind": "rule"},
            headers=hdrs,
            timeout=20,
        )
        task_id = task.get("task_id") if isinstance(task, dict) else None
        if st not in (200, 201) or not task_id:
            problems.append(f"/api/tasks → {st}: {str(task)[:160]}")
        else:
            prompt_body: dict[str, Any] = {
                "generator": "provider",
                "allow_not_ready": True,
                "selection": {"connection_id": conn_id, "model_id": MODEL_PRICED},
            }
            st, prompt = http_json(
                app_url + f"/api/tasks/{task_id}/prompt",
                method="POST",
                payload=prompt_body,
                headers=hdrs,
                timeout=30,
            )
            if st == 403 and isinstance(prompt, dict) and prompt.get("planned"):
                planned = prompt["planned"]
                prompt_body = dict(prompt_body, confirm_paid=True, confirm_hash=planned.get("hash"))
                st, prompt = http_json(
                    app_url + f"/api/tasks/{task_id}/prompt",
                    method="POST",
                    payload=prompt_body,
                    headers=hdrs,
                    timeout=30,
                )
            if st != 200 or not isinstance(prompt, dict):
                problems.append(f"/prompt (provider) → {st}: {str(prompt)[:200]}")
            else:
                text = str(prompt.get("prompt_text") or "")
                if MOCK_TAILORED_MARKER not in text:
                    problems.append("в prompt_text нет MOCK_LLM_TAILORED_PROMPT")
                if UNIQUE_PHRASE not in text:
                    problems.append(f"в prompt_text нет «{UNIQUE_PHRASE}»")
                gen_method = str(prompt.get("generation_method") or "")
                if not gen_method.startswith("provider"):
                    problems.append(f"generation_method={gen_method!r}")
                if prompt.get("model_id") != MODEL_PRICED:
                    problems.append(f"model_id={prompt.get('model_id')!r}")
                st_v, versions = http_json(
                    app_url + f"/api/tasks/{task_id}/versions", timeout=15
                )
                vs = (versions or {}).get("versions") or [] if st_v == 200 else []
                if not any(v.get("source") == "model" for v in vs):
                    problems.append(f"нет версии source=model (sources={[v.get('source') for v in vs]})")
                else:
                    note = "prompt_text с маркером и фразой; source=model; model_id совпал"

        calls_after = mock_stats(mock_url)["chat_calls"]
        if calls_after <= calls_before:
            problems.append(f"chat_calls не вырос: {calls_before}→{calls_after}")
        check(
            "SMOKE-10", "API: сквозная provider-генерация (студия → mock → промпт с маркером)",
            not problems, "; ".join(problems)[:500] or (note + f"; chat_calls {calls_before}→{calls_after}"),
        )

        # ---- SMOKE-11: новый дефолт model-first (F1) ------------------------
        if task_id:
            s11_problems: list[str] = []
            st, prompt = http_json(
                app_url + f"/api/tasks/{task_id}/prompt",
                method="POST",
                payload={},
                headers=hdrs,
                timeout=30,
            )
            if st == 403 and isinstance(prompt, dict) and prompt.get("planned"):
                planned = prompt["planned"]
                st, prompt = http_json(
                    app_url + f"/api/tasks/{task_id}/prompt",
                    method="POST",
                    payload={"confirm_paid": True, "confirm_hash": planned.get("hash")},
                    headers=hdrs,
                    timeout=30,
                )
            if st == 200 and isinstance(prompt, dict):
                text = str(prompt.get("prompt_text") or "")
                if MOCK_TAILORED_MARKER not in text:
                    s11_problems.append("в prompt_text нет маркера модели (похоже на шаблон)")
                if "Сгенерирован шаблонным генератором" in text or str(
                    prompt.get("generation_method") or ""
                ) == "template":
                    s11_problems.append("сработал офлайн-шаблон вместо модели")
                detail = str(prompt.get("detail") or "")
            else:
                raw_detail = prompt.get("detail") if isinstance(prompt, dict) else str(prompt)
                detail = f"status={st}; detail={str(raw_detail)[:180]}"
            if s11_problems or st != 200:
                skip_or_fail(
                    "SMOKE-11",
                    "API: новый дефолт model-first — POST /prompt {} → provider + автовыбор модели",
                    "; ".join(s11_problems) or detail,
                )
            else:
                record(
                    "SMOKE-11",
                    "API: новый дефолт model-first — POST /prompt {} → provider + автовыбор модели",
                    "PASS",
                    "200; промпт с маркером модели; без анкеты/шаблона",
                )
    finally:
        if created_conn:
            try:
                delete_connection(app_url, created_conn)
            except Exception:
                pass
    st, conns = http_json(app_url + "/api/connections", timeout=10)
    saved_list = conns.get("connections") if isinstance(conns, dict) else None
    check(
        "SMOKE-12", "smoke убрал временное подключение (чистый data-dir для UI)",
        st == 200 and saved_list == [],
        f"connections={len(saved_list) if isinstance(saved_list, list) else saved_list}",
    )


# ---------------------------------------------------------------------------
# Playwright Python: ленивый импорт (в .venv пакета нет — берём глобальный)
# ---------------------------------------------------------------------------

def _playwright_candidates() -> list[str]:
    cands: list[str] = []
    env_site = os.environ.get("GEPA_PLAYWRIGHT_SITE")
    if env_site:
        cands.append(env_site)
    patterns = [
        r"D:\Python3*\Lib\site-packages",
        r"C:\Python3*\Lib\site-packages",
        os.path.expandvars(r"%LOCALAPPDATA%\Programs\Python\Python3*\Lib\site-packages"),
        os.path.expandvars(r"%PROGRAMFILES%\Python3*\Lib\site-packages"),
    ]
    for pat in patterns:
        try:
            cands.extend(sorted(glob.glob(pat), reverse=True))
        except Exception:
            pass
    # Спросим у системного интерпретатора его site-packages (быстро, с таймаутом).
    for argv in (["py", "-3", "-c", "import site; print(site.getsitepackages()[0])"],
                 ["python", "-c", "import site; print(site.getsitepackages()[0])"]):
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=8)
            line = (proc.stdout or "").strip().splitlines()
            if proc.returncode == 0 and line and line[0]:
                cands.append(line[0])
        except Exception:
            pass
    # Уникальные, существующие
    seen: set[str] = set()
    result: list[str] = []
    for cand in cands:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        result.append(cand)
    return result


def _load_playwright():
    """Вернуть (sync_playwright, TimeoutError) или None (причина в _PLAYWRIGHT_IMPORT_ERROR)."""
    global _PLAYWRIGHT_IMPORT_ERROR
    try:
        from playwright.sync_api import (  # noqa: PLC0415
            TimeoutError as PWTimeoutError,
            sync_playwright,
        )
        return sync_playwright, PWTimeoutError
    except Exception as exc:  # noqa: BLE001
        errors = [f"{type(exc).__name__}: {exc}"]
    for cand in _playwright_candidates():
        cand_path = Path(cand)
        if not (cand_path / "playwright" / "__init__.py").is_file():
            continue
        if str(cand_path) in sys.path:
            continue
        sys.path.insert(0, str(cand_path))
        for mod in list(sys.modules):
            if mod == "playwright" or mod.startswith("playwright."):
                sys.modules.pop(mod, None)
        try:
            from playwright.sync_api import (  # noqa: PLC0415
                TimeoutError as PWTimeoutError,
                sync_playwright,
            )
            return sync_playwright, PWTimeoutError
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{cand}: {type(exc).__name__}: {exc}")
    _PLAYWRIGHT_IMPORT_ERROR = (
        "playwright (Python sync API) недоступен: " + "; ".join(errors)[:400]
    )
    return None


# ---------------------------------------------------------------------------
# UI-хелперы
# ---------------------------------------------------------------------------

SEL: dict[str, list[str]] = {
    "task_input": ['[data-testid="task-input"]', "#request-text"],
    "generate_btn": ['[data-testid="generate-ai-btn"]', "#btn-submit-task"],
    "model_select": ['[data-testid="prompt-model-select"]', "#prompt-gen-model"],
    "prompt_result": ['[data-testid="prompt-result"]', "#prompt-result-slot .prompt-result"],
    "prompt_output": [
        '[data-testid="prompt-output"]',
        '[data-testid="prompt-result"] .prompt-output',
        '[data-testid="prompt-result"] pre',
        '[data-testid="prompt-result"] [data-testid="prompt-text"]',
    ],
    "prompt_version": [
        '[data-testid="prompt-version"]',
        '#new-versions-list [data-testid="prompt-version"]',
        '[data-testid="prompt-result"] .version-card',
    ],
    "price_card": ['[data-testid="price-required-card"]', ".price-required-card"],
    "save_price_run": [
        '[data-testid="save-price-and-run"]',
        ".price-required-card button.btn-primary",
    ],
    "confirm_paid": [
        '[data-testid="confirm-paid-btn"]',
        '[data-testid="budget-confirm-btn"]',
        ".budget-confirm button.btn-primary",
    ],
    "active_model_badge": ['[data-testid="active-model-badge"]', ".model-indicator"],
    "improve_btn": ['[data-testid="prompt-improve-btn"]'],
    "help_tip": [".help-tip"],
    "tooltip": ['[role="tooltip"]'],
    "section_guide": ["details.section-guide"],
}

#: Глобальные сборщики (наполняются из page.on(...) в make_context).
PAGE_ERRORS: list[dict[str, str]] = []
CONSOLE_ERRORS: list[dict[str, str]] = []
REQUESTS: list[dict[str, str]] = []
PROMPT_REQUESTS: list[dict[str, Any]] = []


def locator_first(page, selectors: list[str], *, visible: bool = False):
    """Первый подходящий локатор из списка селекторов (или None)."""
    for selector in selectors:
        try:
            loc = page.locator(selector)
            count = loc.count()
        except Exception:
            continue
        for index in range(min(count, 8)):
            item = loc.nth(index)
            try:
                if not visible or item.is_visible():
                    return item
            except Exception:
                continue
    return None


def wait_any(page, selectors: list[str], timeout_ms: int = 20000, *, visible: bool = True):
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        item = locator_first(page, selectors, visible=visible)
        if item is not None:
            return item
        page.wait_for_timeout(120)
    return None


def make_context(
    browser,
    scenario: str,
    *,
    width: int = 1280,
    height: int = 900,
    color_scheme: str = "dark",
    touch: bool = False,
    mobile: bool = False,
):
    context = browser.new_context(
        viewport={"width": width, "height": height},
        color_scheme=color_scheme,
        locale="ru-RU",
        has_touch=bool(touch),
        is_mobile=bool(mobile),
    )
    page = context.new_page()

    def _on_pageerror(err) -> None:  # noqa: ANN001
        PAGE_ERRORS.append({"scenario": scenario, "message": str(err)[:400]})

    def _on_console(msg) -> None:
        try:
            if msg.type == "error":
                CONSOLE_ERRORS.append({"scenario": scenario, "text": msg.text[:300]})
        except Exception:
            pass

    def _on_request(req) -> None:
        try:
            REQUESTS.append({"scenario": scenario, "url": req.url, "method": req.method})
            if (
                req.method == "POST"
                and "/api/tasks/" in req.url
                and req.url.rstrip("/").endswith("/prompt")
            ):
                raw = req.post_data
                body: Any = None
                if raw:
                    try:
                        body = json.loads(raw)
                    except Exception:
                        body = {"_raw": raw[:500]}
                PROMPT_REQUESTS.append({"scenario": scenario, "url": req.url, "body": body})
        except Exception:
            pass

    page.on("pageerror", _on_pageerror)
    page.on("console", _on_console)
    page.on("request", _on_request)
    return context, page


def goto_app(page, app_url: str) -> None:
    page.goto(app_url + "/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(400)


def shot(page, screenshots_dir: Path, filename: str) -> bool:
    try:
        screenshots_dir.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(screenshots_dir / filename), full_page=True)
        return True
    except Exception:
        return False


def visible_text_present(page, text: str, containers: Optional[list[str]] = None) -> bool:
    """Есть ли видимый текст внутри контейнеров (или в body)."""
    return bool(page.evaluate(
        """([text, containers]) => {
          const roots = containers && containers.length
            ? Array.from(document.querySelectorAll(containers.join(',')))
            : [document.body];
          for (const root of roots) {
            const r = root.getBoundingClientRect();
            if (r.width <= 0 || r.height <= 0) continue;
            if ((root.innerText || '').includes(text)) return true;
          }
          return false;
        }""",
        [text, containers or []],
    ))


def body_snippet(page) -> str:
    try:
        return str(page.evaluate(
            "() => (document.body.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 260)"
        ))
    except Exception:
        return ""


def set_theme(page, value: str) -> bool:
    for selector in (
        f'[data-testid="theme-btn-{value}"]',
        f'.theme-switch [data-theme-value="{value}"]',
    ):
        loc = page.locator(selector).first
        try:
            if loc.count() and loc.is_visible():
                loc.click()
                page.wait_for_timeout(220)
                return True
        except Exception:
            continue
    return False


def tab_nav(page, name: str) -> bool:
    for selector in (f'[data-testid="nav-{name}"]', f'[data-nav-link="{name}"]'):
        loc = page.locator(selector).first
        try:
            if loc.count():
                loc.click()
                page.wait_for_timeout(320)
                return True
        except Exception:
            continue
    return False


def new_ui_ready(page) -> tuple[bool, str]:
    """Готов ли экран «Новый промпт» к model-first сценариям."""
    select_loc = locator_first(page, SEL["model_select"], visible=True)
    if select_loc is None:
        return False, (
            "нет видимого селектора модели [data-testid=\"prompt-model-select\"]/"
            "#prompt-gen-model на экране «Новый промпт» — новый model-first UI ещё не интегрирован"
        )
    button_loc = locator_first(page, SEL["generate_btn"], visible=True)
    if button_loc is None:
        return False, "нет видимой главной кнопки генерации [data-testid=\"generate-ai-btn\"]"
    input_loc = locator_first(page, SEL["task_input"], visible=True)
    if input_loc is None:
        return False, "нет видимого поля сырья [data-testid=\"task-input\"]/#request-text"
    return True, ""


def select_model(page, model_id: str, timeout_ms: int = 15000) -> dict[str, Any]:
    """Выбрать модель в селекте (native select) по её model_id."""
    select_loc = wait_any(page, SEL["model_select"], timeout_ms=timeout_ms, visible=True)
    if select_loc is None:
        return {"ok": False, "reason": "селектор модели не виден"}
    deadline = time.time() + timeout_ms / 1000.0
    last: dict[str, Any] = {"ok": False, "reason": "опции не загрузились"}
    while time.time() < deadline:
        last = select_loc.evaluate(
            """(sel, mid) => {
              const opts = Array.from(sel.options || []);
              if (!opts.length) return {ok: false, reason: 'no-options'};
              const opt = opts.find(o => (o.textContent || '').includes(mid) || (o.value || '').includes(mid));
              if (!opt) {
                return {ok: false, reason: 'not-found',
                        options: opts.map(o => (o.textContent || '').trim()).slice(0, 14)};
              }
              sel.value = opt.value;
              sel.dispatchEvent(new Event('input', {bubbles: true}));
              sel.dispatchEvent(new Event('change', {bubbles: true}));
              return {ok: true, value: opt.value, text: (opt.textContent || '').trim()};
            }""",
            model_id,
        )
        if last.get("ok"):
            page.wait_for_timeout(150)
            return last
        page.wait_for_timeout(250)
    return last


def selected_model_text(page) -> str:
    loc = locator_first(page, SEL["model_select"], visible=True)
    if loc is None:
        return ""
    try:
        return str(loc.evaluate(
            """(sel) => {
              const o = sel.options && sel.options[sel.selectedIndex];
              return o ? ((o.textContent || '') + ' | ' + (o.value || '')) : '';
            }"""
        ))
    except Exception:
        return ""


def fill_task(page, text: str) -> bool:
    inp = wait_any(page, SEL["task_input"], timeout_ms=10000, visible=True)
    if inp is None:
        return False
    inp.fill(text)
    page.wait_for_timeout(120)
    return True


def click_generate(page) -> bool:
    btn = wait_any(page, SEL["generate_btn"], timeout_ms=8000, visible=True)
    if btn is None:
        return False
    btn.click()
    return True


def maybe_confirm_paid(page, timeout_ms: int = 3500) -> bool:
    """Если после действия появилась кнопка подтверждения платного запроса — нажать."""
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        btn = locator_first(page, SEL["confirm_paid"], visible=True)
        if btn is not None:
            try:
                btn.click()
                page.wait_for_timeout(250)
                return True
            except Exception:
                pass
        page.wait_for_timeout(120)
    return False


def wait_prompt_output(page, expects: Optional[str] = None, timeout_ms: int = 30000,
                       *, absent: Optional[str] = None):
    """Дождаться видимого prompt-output (и подстроки expects / отсутствия absent)."""
    deadline = time.time() + timeout_ms / 1000.0
    last_text = ""
    while time.time() < deadline:
        out = locator_first(page, SEL["prompt_output"], visible=True)
        if out is not None:
            try:
                last_text = out.inner_text()
            except Exception:
                last_text = ""
            conditions_ok = True
            if expects and expects not in last_text:
                conditions_ok = False
            if absent and absent in last_text:
                conditions_ok = False
            if conditions_ok:
                return out, last_text
        page.wait_for_timeout(180)
    return None, last_text


def _fill_price_card(page, price_in: float, price_out: float) -> tuple[bool, str, Any]:
    """Заполнить поля цены в price-required-card. Вернуть (ok, note, card_locator)."""
    card = wait_any(page, SEL["price_card"], timeout_ms=12000, visible=True)
    if card is None:
        return False, "price-required-card не появилась", None
    filled = False
    # 1) Явные testid (координатор выставит их в карточке).
    in_loc = card.locator('[data-testid="price-input-in"]').first
    out_loc = card.locator('[data-testid="price-input-out"]').first
    if in_loc.count() and out_loc.count():
        in_loc.fill(str(price_in))
        out_loc.fill(str(price_out))
        filled = True
    else:
        # 2) Fallback: числовые поля карточки по порядку (вход, выход).
        fields = card.locator('input[type="number"], input[inputmode="decimal"]')
        count = fields.count()
        if count >= 2:
            fields.nth(0).fill(str(price_in))
            fields.nth(1).fill(str(price_out))
            filled = True
        elif count == 1:
            fields.nth(0).fill(str(price_in))
            filled = True
        else:
            # 3) Совсем общий fallback: любые input в карточке (первый/второй).
            any_inputs = card.locator("input")
            if any_inputs.count() >= 2:
                any_inputs.nth(0).fill(str(price_in))
                any_inputs.nth(1).fill(str(price_out))
                filled = True
            elif any_inputs.count() == 1:
                any_inputs.nth(0).fill(str(price_in))
                filled = True
    if not filled:
        return False, "в price-required-card не найдены поля цены", card
    page.wait_for_timeout(250)
    return True, "", card


def _price_estimate_nonzero(card) -> tuple[bool, str]:
    """Есть ли в карточке ненулевая оценка стоимости запроса."""
    try:
        text = card.inner_text()
    except Exception:
        text = ""
    # Явный элемент оценки, если координатор его добавит.
    est_text = ""
    try:
        est = card.locator('[data-testid="price-estimate"]').first
        if est.count():
            est_text = est.inner_text()
    except Exception:
        est_text = ""
    source = (est_text + " " + text).strip()
    # Числа рядом с $ / ≈ / «примерно» — это оценка; «4000 токенов» без $
    # оценкой не считается.
    candidates: list[float] = []
    for match in re.finditer(r"(?:\$|≈|~|примерно)\s*\$?\s*(\d+(?:[.,]\d+)?)", source):
        try:
            candidates.append(float(match.group(1).replace(",", ".")))
        except ValueError:
            pass
    if not candidates and est_text:
        for match in re.finditer(r"\d+(?:[.,]\d+)?", est_text):
            try:
                candidates.append(float(match.group(0).replace(",", ".")))
            except ValueError:
                pass
    nonzero = any(value > 0 for value in candidates)
    return nonzero, source[:220]


def _version_texts(page) -> list[str]:
    texts: list[str] = []
    for selector in SEL["prompt_version"]:
        loc = page.locator(selector)
        try:
            count = loc.count()
        except Exception:
            count = 0
        if count:
            for index in range(count):
                try:
                    item = loc.nth(index)
                    if item.is_visible():
                        texts.append(item.inner_text().strip())
                except Exception:
                    continue
            if texts:
                return texts
    return texts


def _wait_versions(page, minimum: int, timeout_ms: int = 8000) -> list[str]:
    deadline = time.time() + timeout_ms / 1000.0
    texts: list[str] = []
    while time.time() < deadline:
        texts = _version_texts(page)
        if len(texts) >= minimum:
            return texts
        page.wait_for_timeout(200)
    return _version_texts(page)


def _click_version(page, number: int) -> bool:
    """Кликнуть версию по номеру (текст «Версия №N»)."""
    for selector in SEL["prompt_version"]:
        loc = page.locator(selector)
        try:
            count = loc.count()
        except Exception:
            count = 0
        for index in range(count):
            item = loc.nth(index)
            try:
                if not item.is_visible():
                    continue
                txt = item.inner_text()
                if re.search(rf"№\s*{number}\b", txt) or f"Версия {number}" in txt:
                    item.click()
                    page.wait_for_timeout(300)
                    return True
            except Exception:
                continue
    return False


# ---------------------------------------------------------------------------
# Сценарий 1: сырьё → сразу ИИ без анкеты
# ---------------------------------------------------------------------------

def scenario_1(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "S1"
    name = "Сырьё → сразу ИИ без анкеты (model-first, один клик)"
    problems: list[str] = []
    context, page = make_context(browser, sid)
    try:
        goto_app(page, app_url)
        ready, reason = new_ui_ready(page)
        if not ready:
            skip_or_fail(sid, name, reason)
            return
        calls_before = mock_stats(mock_url)["chat_calls"]
        chosen = select_model(page, MODEL_PRICED)
        if not chosen.get("ok"):
            problems.append(f"не удалось выбрать {MODEL_PRICED}: {chosen}")
        if not fill_task(page, TASK_TEXT):
            problems.append("не заполнилось поле сырья")
        if not click_generate(page):
            problems.append("не нажалась главная кнопка генерации")
        maybe_confirm_paid(page, 4500)
        output, text = wait_prompt_output(page, MOCK_TAILORED_MARKER, 35000)
        if output is None:
            problems.append(
                f"результат с {MOCK_TAILORED_MARKER} не появился за 35с; на экране: {body_snippet(page)}"
            )
        else:
            if UNIQUE_PHRASE not in text:
                problems.append(f"в промпте нет уникальной фразы «{UNIQUE_PHRASE}»")
        # Анкеты быть не должно.
        if visible_text_present(page, "Вопрос 1 из", ["#task-state", "#prompt-result-slot", "#new-prompt-card"]):
            problems.append("показаны уточняющие вопросы («Вопрос 1 из …») — анкета в основном потоке")
        if visible_text_present(page, "Обязательный", ["#task-state", ".questions", ".question-card"]):
            problems.append("показан бейдж «Обязательный» — анкета в основном потоке")
        # Результат на том же экране.
        same = page.evaluate(
            """() => {
              const res = document.querySelector('[data-testid="prompt-result"]');
              if (!res) return {ok: false, why: 'нет [data-testid="prompt-result"]'};
              const r = res.getBoundingClientRect();
              if (r.width <= 0 || r.height <= 0) return {ok: false, why: 'prompt-result не виден'};
              const newSec = document.querySelector('#section-new');
              if (newSec && newSec.hidden) return {ok: false, why: '#section-new скрыт'};
              if (newSec && !newSec.contains(res)) return {ok: false, why: 'prompt-result вне #section-new'};
              const promptSec = document.querySelector('#section-prompt');
              if (promptSec && !promptSec.hidden) return {ok: false, why: 'открыт раздел «Эксперименты»'};
              return {ok: true};
            }"""
        )
        if not same.get("ok"):
            problems.append("результат не на том же экране: " + str(same.get("why")))
        # Маркер в DOM и отсутствие шаблонного текста.
        html = page.content()
        if MOCK_TAILORED_MARKER not in html:
            problems.append("в DOM нет маркера MOCK_LLM_TAILORED_PROMPT")
        if "Сгенерирован шаблонным генератором" in html:
            problems.append("в DOM есть «Сгенерирован шаблонным генератором» (офлайн-шаблон)")
        # Модель действительно вызвана.
        stats_after = mock_stats(mock_url)
        raf_in_msgs = any(UNIQUE_PHRASE in m for m in stats_after["last_user_messages"][-8:])
        if stats_after["chat_calls"] <= calls_before:
            problems.append(
                f"chat_calls не вырос ({calls_before}→{stats_after['chat_calls']}) — модель не вызывалась"
            )
        if not raf_in_msgs:
            problems.append("в last_user_messages mock нет текста задачи («вишнёвый раф»)")
        # Версия показывает источник «модель/ИИ».
        versions = _wait_versions(page, 1, 6000)
        if not versions:
            problems.append("список версий промпта пуст (нет [data-testid=\"prompt-version\"])")
        else:
            source_ok = any(
                ("модель" in v.lower()) or (MODEL_PRICED in v) or ("ИИ" in v)
                for v in versions
            )
            if not source_ok:
                problems.append(f"версия не показывает источник «модель/ИИ»: {versions[:2]}")
        # Скриншот ключевого состояния.
        set_theme(page, "dark")
        page.wait_for_timeout(250)
        shot(page, screenshots_dir, "ai-ux-result-1280-dark.png")
        finish(
            sid, name, problems,
            f"один клик → промпт с {MOCK_TAILORED_MARKER} и «{UNIQUE_PHRASE}»; "
            f"chat_calls {calls_before}→{stats_after['chat_calls']}; версий: {len(versions)}",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 2: неизвестная цена → price-required-card → сохранение и запуск
# ---------------------------------------------------------------------------

def _price_badge_state(page, app_url: str, model_id: str) -> tuple[bool, str]:
    """Проверить в карточке подключения, что у модели исчез бейдж «Цена не указана».

    Возвращает (ok, note): ok=True — строка модели найдена и бейджа нет.
    """
    if not tab_nav(page, "providers"):
        return False, "не удалось открыть вкладку «Модели и подключения»"
    # Дождаться карточки подключения и её моделей.
    deadline = time.time() + 12.0
    row: Optional[dict[str, Any]] = None
    while time.time() < deadline:
        row = page.evaluate(
            """(mid) => {
              const rows = Array.from(document.querySelectorAll(
                '[data-testid="card-model-row"], .card-model-item, [data-testid="model-row"]'
              ));
              const hit = rows.find(r => (r.textContent || '').includes(mid)
                || r.getAttribute('data-model-id') === mid);
              if (!hit) return null;
              const text = (hit.textContent || '').replace(/\\s+/g, ' ').trim();
              const badge = hit.querySelector('[data-testid="price-unknown-badge"], .price-badge.is-unknown');
              return {text: text.slice(0, 240), unknown: /Цена не указана/.test(text) || !!badge};
            }""",
            model_id,
        )
        if row is not None:
            break
        page.wait_for_timeout(300)
    if row is None:
        # Fallback: открыть инлайн-редактор карточки и поискать строку там.
        edit = locator_first(page, [
            '[data-testid="card-edit-btn"]',
            '.connection-card button:has-text("Изменить")',
        ], visible=True)
        if edit is not None:
            try:
                edit.click()
                page.wait_for_timeout(600)
            except Exception:
                pass
            row = page.evaluate(
                """(mid) => {
                  const rows = Array.from(document.querySelectorAll(
                    '.card-inline-editor [data-model-id], .card-inline-editor .model-row'
                  ));
                  const hit = rows.find(r => r.getAttribute('data-model-id') === mid
                    || (r.textContent || '').includes(mid));
                  if (!hit) return null;
                  const text = (hit.textContent || '').replace(/\\s+/g, ' ').trim();
                  const badge = hit.querySelector('[data-testid="price-unknown-badge"], .price-badge.is-unknown');
                  return {text: text.slice(0, 240), unknown: /Цена не указана/.test(text) || !!badge};
                }""",
                model_id,
            )
    if row is None:
        return False, f"строка модели {model_id} не найдена в карточке подключения"
    if row.get("unknown"):
        return False, f"бейдж «Цена не указана» у {model_id} всё ещё виден: {row.get('text')}"
    return True, f"бейджа «Цена не указана» у {model_id} нет: {str(row.get('text'))[:120]}"


def scenario_2(browser, app_url: str, mock_base: str, mock_url: str,
               screenshots_dir: Path) -> None:
    sid = "S2"
    name = "Неизвестная цена: price-required-card → ввод цены → сохранение и запуск"
    problems: list[str] = []
    context, page = make_context(browser, sid)
    try:
        goto_app(page, app_url)
        ready, reason = new_ui_ready(page)
        if not ready:
            skip_or_fail(sid, name, reason)
            return
        chosen = select_model(page, MODEL_ZAI)
        if not chosen.get("ok"):
            problems.append(f"не удалось выбрать {MODEL_ZAI}: {chosen}")
        if not fill_task(page, TASK_TEXT):
            problems.append("не заполнилось поле сырья")
        calls_before = mock_stats(mock_url)["chat_calls"]
        if not click_generate(page):
            problems.append("не нажалась главная кнопка генерации")
        card = wait_any(page, SEL["price_card"], timeout_ms=15000, visible=True)
        if card is None:
            problems.append(
                "нет видимой [data-testid=\"price-required-card\"] после «Создать промпт» "
                f"для модели без цены; на экране: {body_snippet(page)}"
            )
            finish(sid, name, problems, "")
            return
        # До ввода цены не должно быть шаблонного результата и анкеты.
        if "MOCK_LLM" in page.content():
            problems.append("до ввода цены уже показан промпт (не должно быть)")
        if visible_text_present(page, "Сгенерирован шаблонным генератором",
                                ["#prompt-result-slot", "[data-testid=\"prompt-result\"]"]):
            problems.append("показан шаблонный результат вместо запроса цены")
        if visible_text_present(page, "Вопрос 1 из", ["#task-state", "#new-prompt-card"]):
            problems.append("показана анкета вместо price-required-card")
        # Ввести цену 0.5 / 1.5.
        filled, fill_note, card = _fill_price_card(page, 0.5, 1.5)
        if not filled:
            problems.append(fill_note)
        else:
            # Ненулевая оценка стоимости (может появиться с задержкой).
            est_ok = False
            est_text = ""
            deadline = time.time() + 3.0
            while time.time() < deadline:
                est_ok, est_text = _price_estimate_nonzero(card)
                if est_ok:
                    break
                page.wait_for_timeout(150)
            if not est_ok:
                problems.append(f"не видна ненулевая оценка стоимости: {est_text[:160]}")
            # Нажать «Сохранить цену и запустить».
            save_btn = wait_any(page, SEL["save_price_run"], timeout_ms=5000, visible=True)
            if save_btn is None:
                save_btn = locator_first(page, [
                    'button:has-text("Сохранить цену и запустить")',
                    'button:has-text("Сохранить цену")',
                ], visible=True)
            if save_btn is None:
                problems.append("нет кнопки [data-testid=\"save-price-and-run\"]")
            else:
                save_btn.click()
                maybe_confirm_paid(page, 6000)
                output, text = wait_prompt_output(page, MOCK_TAILORED_MARKER, 35000)
                if output is None:
                    problems.append(
                        f"после сохранения цены промпт с {MOCK_TAILORED_MARKER} не появился; "
                        f"на экране: {body_snippet(page)}"
                    )
                # Цена сохранилась в бэкенде.
                conn_id = single_connection_id(app_url)
                zai = model_entry(app_url, conn_id, MODEL_ZAI)
                if not zai:
                    problems.append("не удалось прочитать модель zai из /api/models")
                else:
                    pin = zai.get("price_input_per_1m")
                    pout = zai.get("price_output_per_1m")
                    if pin is None or pout is None or abs(float(pin) - 0.5) > 1e-9 or abs(float(pout) - 1.5) > 1e-9:
                        problems.append(f"цена в бэкенде не сохранилась: {pin}/{pout}")
                # chat_calls вырос.
                calls_after = mock_stats(mock_url)["chat_calls"]
                if calls_after <= calls_before:
                    problems.append(f"chat_calls не вырос ({calls_before}→{calls_after})")
                # Промпт с маркером модели (по перехвату POST и/или по DOM).
                recent = [r for r in PROMPT_REQUESTS if r.get("scenario") == sid]
                sel_ok = any(
                    _find_model_id(r.get("body")) == MODEL_ZAI for r in recent
                )
                dom_ok = MODEL_ZAI in page.content()
                if not (sel_ok or dom_ok):
                    problems.append("в запросе/результате нет model_id zai-glm-5-3-flash")
                if output is not None and UNIQUE_PHRASE not in text:
                    problems.append(f"в промпте нет «{UNIQUE_PHRASE}»")
                if output is not None and MOCK_THINKING_MARKER in text:
                    problems.append("thinking-текст модели утёк в готовый промпт")
                # Бейдж «Цена не указана» у модели исчез.
                badge_ok, badge_note = _price_badge_state(page, app_url, MODEL_ZAI)
                if not badge_ok:
                    problems.append(badge_note)
                set_theme(page, "dark")
                page.wait_for_timeout(250)
                shot(page, screenshots_dir, "ai-ux-price-1280-dark.png")
                finish(
                    sid, name, problems,
                    f"цена 0.5/1.5 сохранена; chat_calls {calls_before}→{calls_after}; "
                    f"{badge_note[:110]}",
                )
                return
        finish(sid, name, problems, "")
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 3: «Улучшить» через ИИ (v1 → v2)
# ---------------------------------------------------------------------------

def scenario_3(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "S3"
    name = "«Улучшить» через ИИ: v2 с MOCK_LLM_IMPROVED_V2, версий +1, переключение версий"
    problems: list[str] = []
    context, page = make_context(browser, sid)
    try:
        goto_app(page, app_url)
        ready, reason = new_ui_ready(page)
        if not ready:
            skip_or_fail(sid, name, reason)
            return
        chosen = select_model(page, MODEL_PRICED)
        if not chosen.get("ok"):
            problems.append(f"не удалось выбрать {MODEL_PRICED}: {chosen}")
        if not fill_task(page, TASK_TEXT):
            problems.append("не заполнилось поле сырья")
        if not click_generate(page):
            problems.append("не нажалась главная кнопка генерации")
        maybe_confirm_paid(page, 4500)
        output, v1_text = wait_prompt_output(page, MOCK_TAILORED_MARKER, 35000, absent=MOCK_IMPROVED_MARKER)
        if output is None:
            problems.append(f"v1 с {MOCK_TAILORED_MARKER} не появился; на экране: {body_snippet(page)}")
            finish(sid, name, problems, "")
            return
        versions_v1 = _wait_versions(page, 1, 6000)
        n1 = len(versions_v1)
        if n1 < 1:
            problems.append("после v1 список версий пуст")
        calls_before = mock_stats(mock_url)["chat_calls"]
        # Нажать «Улучшить».
        improve = locator_first(page, SEL["improve_btn"], visible=True)
        if improve is None:
            improve = locator_first(page, [
                '[data-testid="prompt-result"] button:has-text("Улучшить")',
                'button:has-text("Улучшить")',
            ], visible=True)
        if improve is None:
            problems.append("нет кнопки «Улучшить»")
            finish(sid, name, problems, "")
            return
        improve.click()
        maybe_confirm_paid(page, 6000)
        output2, v2_text = wait_prompt_output(page, MOCK_IMPROVED_MARKER, 35000)
        if output2 is None:
            problems.append(
                f"v2 с {MOCK_IMPROVED_MARKER} не появился (модель не отдала улучшенный вариант?); "
                f"на экране: {body_snippet(page)}"
            )
            finish(sid, name, problems, "")
            return
        if UNIQUE_PHRASE not in v2_text:
            problems.append(f"в v2 нет «{UNIQUE_PHRASE}»")
        calls_after = mock_stats(mock_url)["chat_calls"]
        if calls_after <= calls_before:
            problems.append(f"chat_calls не вырос при «Улучшить» ({calls_before}→{calls_after})")
        versions_v2 = _wait_versions(page, n1 + 1, 8000)
        if len(versions_v2) != n1 + 1:
            problems.append(f"версий должно стало быть {n1 + 1}, сейчас {len(versions_v2)}")
        # v1 доступна: клик по версии №1 → текст v1 (без IMPROVED_V2).
        if _click_version(page, 1):
            out_v1, text_v1 = wait_prompt_output(
                page, MOCK_TAILORED_MARKER, 6000, absent=MOCK_IMPROVED_MARKER
            )
            if out_v1 is None:
                problems.append(
                    "после клика по версии №1 показан не v1 (нет TAILORED без IMPROVED_V2): "
                    + body_snippet(page)[:160]
                )
        else:
            problems.append("не найдена кнопка версии №1 для переключения")
        # Возврат к v2 (последний номер).
        last_number = n1 + 1
        if _click_version(page, last_number):
            out_v2, _ = wait_prompt_output(page, MOCK_IMPROVED_MARKER, 6000)
            if out_v2 is None:
                problems.append("после возврата к последней версии не показан MOCK_LLM_IMPROVED_V2")
        else:
            problems.append(f"не найдена кнопка версии №{last_number} для возврата к v2")
        # diff-строки (если diff-блок есть).
        diff_info = page.evaluate(
            """() => {
              const sels = ['[data-testid="prompt-diff"]', '.version-diff', '.diff-view', '.diff-lines', '.diff'];
              for (const sel of sels) {
                for (const box of document.querySelectorAll(sel)) {
                  const r = box.getBoundingClientRect();
                  if (r.width <= 0 || r.height <= 0) continue;
                  const lines = Array.from(box.querySelectorAll('.diff-line, li, tr, pre, div'))
                    .filter(el => (el.textContent || '').trim().length > 0 && el.getBoundingClientRect().height > 0);
                  if (lines.length > 0) return {found: true, lines: lines.length, text: (box.textContent || '').slice(0, 120)};
                }
              }
              return {found: false};
            }"""
        )
        if not diff_info.get("found"):
            record("S3-DIFF", "diff v1↔v2 видим (опционально)", "SKIP",
                   "diff-блок не найден в DOM — проверка пропущена (опционально)")
        # Скриншот.
        set_theme(page, "dark")
        page.wait_for_timeout(250)
        shot(page, screenshots_dir, "ai-ux-versions-1280-dark.png")
        finish(
            sid, name, problems,
            f"v1→v2 ({MOCK_IMPROVED_MARKER}); chat_calls {calls_before}→{calls_after}; "
            f"версий {n1}→{len(versions_v2)}; переключение v1/v2 работает",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 4: видимость модели, смена селекта, чипсы примеров
# ---------------------------------------------------------------------------

def scenario_4(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "S4"
    name = "Видимость модели: бейдж на вкладках, селектор/primary, смена модели, чипсы"
    problems: list[str] = []
    context, page = make_context(browser, sid)
    try:
        goto_app(page, app_url)
        ready, reason = new_ui_ready(page)
        if not ready:
            skip_or_fail(sid, name, reason)
            return
        # Бейдж модели на основных вкладках.
        tabs = ["new", "prompt", "history", "providers", "chains"]
        badge_texts: list[str] = []
        for tab in tabs:
            if tab != "new":
                tab_nav(page, tab)
            badge = locator_first(page, SEL["active_model_badge"], visible=True)
            if badge is None:
                problems.append(f"на вкладке «{tab}» не виден [data-testid=\"active-model-badge\"]/.model-indicator")
            else:
                try:
                    badge_texts.append(badge.inner_text().strip())
                except Exception:
                    pass
        if badge_texts and not any(
            MODEL_PRICED in t or "Модель" in t or "модель" in t for t in badge_texts
        ):
            problems.append(f"бейдж не показывает модель: {badge_texts[:2]}")
        tab_nav(page, "new")
        # Селектор модели виден и выбрана основная (priced-model-1).
        select_loc = locator_first(page, SEL["model_select"], visible=True)
        if select_loc is None:
            problems.append("селектор модели в карточке промпта не виден")
        else:
            current = selected_model_text(page)
            if MODEL_PRICED not in current:
                problems.append(f"по умолчанию выбрана не основная модель: {current}")
        # Смена селекта на другую модель → генерация с её model_id.
        switched = select_model(page, MODEL_ZAI)
        if not switched.get("ok"):
            problems.append(f"не удалось переключить селект на {MODEL_ZAI}: {switched}")
        if not fill_task(page, TASK_TEXT):
            problems.append("не заполнилось поле сырья")
        calls_before = mock_stats(mock_url)["chat_calls"]
        requests_before = len(PROMPT_REQUESTS)
        if not click_generate(page):
            problems.append("не нажалась главная кнопка генерации")
        # Если у zai ещё нет цены (S2 не выполнялся) — появится price-required-card.
        price_card = wait_any(page, SEL["price_card"], timeout_ms=4000, visible=True)
        if price_card is not None:
            filled, fill_note, card = _fill_price_card(page, 0.5, 1.5)
            if not filled:
                problems.append(fill_note)
            else:
                save_btn = wait_any(page, SEL["save_price_run"], timeout_ms=4000, visible=True)
                if save_btn is not None:
                    save_btn.click()
        maybe_confirm_paid(page, 6000)
        output, text = wait_prompt_output(page, MOCK_TAILORED_MARKER, 35000)
        if output is None:
            problems.append(f"после смены модели промпт не появился; на экране: {body_snippet(page)}")
        elif MOCK_THINKING_MARKER in text:
            problems.append("thinking-текст модели утёк в готовый промпт (chunked content)")
        new_requests = PROMPT_REQUESTS[requests_before:]
        sel_ids = [_find_model_id(r.get("body")) for r in new_requests]
        if MODEL_ZAI not in sel_ids:
            # Fallback: проверка по DOM (источник версии / бейдж).
            if MODEL_ZAI not in page.content() and not any(MODEL_ZAI in t for t in badge_texts):
                problems.append(f"генерация не пошла с {MODEL_ZAI}: selection в запросах={sel_ids}")
        stats_after = mock_stats(mock_url)
        if stats_after["chat_calls"] <= calls_before:
            problems.append(f"chat_calls не вырос после смены модели ({calls_before}→{stats_after['chat_calls']})")
        if not any(UNIQUE_PHRASE in m for m in stats_after["last_user_messages"][-4:]):
            problems.append("в последнем сообщении mock нет текста задачи («вишнёвый раф»)")
        # Чипсы примеров: клик подставляет текст в поле, поле можно править.
        chip = locator_first(page, [
            '[data-testid="example-chip"]',
            "#examples-list button",
            "#examples-list .chip",
            ".examples .chip",
            ".chips .chip",
            ".examples button",
        ], visible=True)
        chip_note = ""
        if chip is None:
            # Возможно, чипсы в свёрнутом «Дополнительно» — раскроем и проверим.
            hidden_chip = locator_first(page, [
                '[data-testid="example-chip"]',
                "#examples-list button",
                "#examples-list .chip",
                ".examples .chip",
                ".chips .chip",
            ], visible=False)
            if hidden_chip is not None:
                chip_note = "чипсы примеров скрыты (не видны под полем — должны быть на виду)"
                page.evaluate(
                    "() => { const d = document.querySelector('#new-advanced'); if (d) d.open = true; }"
                )
                page.wait_for_timeout(250)
                chip = locator_first(page, [
                    '[data-testid="example-chip"]',
                    "#examples-list button",
                    "#examples-list .chip",
                    ".examples .chip",
                    ".chips .chip",
                    ".examples button",
                ], visible=True)
        if chip is None:
            problems.append("не найдены чипсы примеров задачи")
        elif chip_note:
            problems.append(chip_note)
        else:
            try:
                chip.click()
                page.wait_for_timeout(300)
                inp = locator_first(page, SEL["task_input"], visible=True)
                value_after = inp.input_value() if inp is not None else ""
                if len(value_after.strip()) < 10:
                    problems.append("клик по чипсу примера не подставил текст в поле")
                else:
                    edited = value_after + " Правка пользователя"
                    inp.fill(edited)
                    page.wait_for_timeout(150)
                    if inp.input_value() != edited:
                        problems.append("поле сырья не поддаётся правке после подстановки примера")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"ошибка проверки чипсов: {type(exc).__name__}: {exc}")
        set_theme(page, "dark")
        page.wait_for_timeout(200)
        shot(page, screenshots_dir, "ai-ux-model-1280-dark.png")
        finish(
            sid, name, problems,
            f"бейдж виден на {len(tabs)} вкладках; выбран primary {MODEL_PRICED}; "
            f"смена → {MODEL_ZAI} (selection={sel_ids[-2:] if sel_ids else '—'}); "
            f"chat_calls {calls_before}→{stats_after['chat_calls']}; чипсы подставляют текст",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 5: подсказки «?» и инструкции
# ---------------------------------------------------------------------------

def _tooltip_state(page) -> dict[str, Any]:
    """Состояние попапа [role=tooltip] (есть/видим/текст/габариты)."""
    return page.evaluate(
        """() => {
          const tip = document.querySelector('[role="tooltip"]');
          if (!tip) return {present: false, visible: false};
          const r = tip.getBoundingClientRect();
          const cs = getComputedStyle(tip);
          const hidden = tip.hidden || cs.display === 'none' || cs.visibility === 'hidden';
          const visible = !hidden && r.width > 0 && r.height > 0;
          return {
            present: true, visible, hidden,
            text: (tip.innerText || tip.textContent || '').trim(),
            x: r.x, y: r.y, width: r.width, height: r.height,
            vw: window.innerWidth, vh: window.innerHeight,
            scrollHeight: tip.scrollHeight, clientHeight: tip.clientHeight,
            scrollWidth: tip.scrollWidth, clientWidth: tip.clientWidth,
          };
        }"""
    )


def _wait_tooltip_closed(page, timeout_ms: int = 1800) -> bool:
    deadline = time.time() + timeout_ms / 1000.0
    while time.time() < deadline:
        st = _tooltip_state(page)
        if not st.get("present") or not st.get("visible"):
            return True
        page.wait_for_timeout(120)
    return False


def _wait_tooltip_open(page, timeout_ms: int = 1800) -> dict[str, Any]:
    deadline = time.time() + timeout_ms / 1000.0
    last: dict[str, Any] = {"present": False, "visible": False}
    while time.time() < deadline:
        last = _tooltip_state(page)
        if last.get("visible"):
            return last
        page.wait_for_timeout(80)
    return last


def _check_tooltip_geometry(st: dict[str, Any]) -> list[str]:
    problems: list[str] = []
    vw = float(st.get("vw") or 0)
    vh = float(st.get("vh") or 0)
    x = float(st.get("x") or 0)
    y = float(st.get("y") or 0)
    w = float(st.get("width") or 0)
    h = float(st.get("height") or 0)
    if x < -0.5:
        problems.append(f"tooltip x={x:.1f} < 0")
    if x + w > vw + 1.5:
        problems.append(f"tooltip справа за viewport: {x + w:.1f} > {vw:.0f}")
    if y < -0.5:
        problems.append(f"tooltip y={y:.1f} < 0")
    if y + h > vh + 1.5:
        problems.append(f"tooltip ниже viewport: {y + h:.1f} > {vh:.0f}")
    if int(st.get("scrollHeight") or 0) > int(st.get("clientHeight") or 0) + 2:
        problems.append(
            f"текст обрезан по высоте: scrollHeight={st.get('scrollHeight')} clientHeight={st.get('clientHeight')}"
        )
    if int(st.get("scrollWidth") or 0) > int(st.get("clientWidth") or 0) + 2:
        problems.append(
            f"текст обрезан по ширине: scrollWidth={st.get('scrollWidth')} clientWidth={st.get('clientWidth')}"
        )
    return problems


def scenario_5(browser, app_url: str, screenshots_dir: Path) -> None:
    sid = "S5"
    name = "Подсказки «?» и инструкции: ≥20 help-tip, tooltip, focus/Escape, 380px, section-guide"
    problems: list[str] = []
    tips_seen: list[str] = []
    context, page = make_context(browser, sid)
    try:
        goto_app(page, app_url)
        if page.locator(".help-tip").count() == 0:
            skip_or_fail(sid, name, "в интерфейсе нет .help-tip (движок подсказок ещё не интегрирован)")
            return
        set_theme(page, "dark")
        page.wait_for_timeout(150)
        tabs = ["new", "prompt", "history", "providers", "chains"]
        tooltip_shot_made = False
        tooltip_checks = 0
        for tab in tabs:
            if tab != "new":
                tab_nav(page, tab)
            page.wait_for_timeout(250)
            tips = page.locator(".help-tip")
            count = tips.count()
            for index in range(count):
                btn = tips.nth(index)
                try:
                    if not btn.is_visible():
                        continue
                    btn.hover()
                    page.wait_for_timeout(220)
                    st = _wait_tooltip_open(page, 1800)
                    if not st.get("visible"):
                        problems.append(f"вкладка «{tab}», help-tip #{index + 1}: тултип не открылся по hover")
                        continue
                    text = str(st.get("text") or "").strip()
                    tips_seen.append(text)
                    if len(text) < 35:
                        problems.append(f"вкладка «{tab}»: текст подсказки короче 35 символов: «{text[:60]}»")
                    geom = _check_tooltip_geometry(st)
                    for g in geom:
                        problems.append(f"вкладка «{tab}», подсказка #{index + 1}: {g}")
                    tooltip_checks += 1
                    if not tooltip_shot_made and tab == "new":
                        page.wait_for_timeout(120)
                        shot(page, screenshots_dir, "ai-ux-help-tooltip-1280-dark.png")
                        tooltip_shot_made = True
                    # mouseleave закрывает (учитывая grace-задержку).
                    page.mouse.move(3, 3)
                    if not _wait_tooltip_closed(page, 1900):
                        problems.append(f"вкладка «{tab}», help-tip #{index + 1}: тултип не закрылся после mouseleave")
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"вкладка «{tab}», help-tip #{index + 1}: {type(exc).__name__}: {exc}")
        # Уникальность и количество.
        unique_texts = set(tips_seen)
        if len(tips_seen) < 20:
            problems.append(f"видимых .help-tip меньше 20: {len(tips_seen)}")
        if len(unique_texts) != len(tips_seen):
            dupes = len(tips_seen) - len(unique_texts)
            problems.append(f"тексты подсказок не уникальны: повторов {dupes} из {len(tips_seen)}")

        # focus + Escape (возврат фокуса кнопке).
        tab_nav(page, "new")
        page.wait_for_timeout(250)
        first_tip = locator_first(page, [".help-tip"], visible=True)
        if first_tip is None:
            problems.append("на вкладке «Новый промпт» нет видимой .help-tip")
        else:
            try:
                first_tip.focus()
                st = _wait_tooltip_open(page, 1500)
                if not st.get("visible"):
                    problems.append("тултип не открылся по focus")
                page.keyboard.press("Escape")
                if not _wait_tooltip_closed(page, 1500):
                    problems.append("Escape не закрыл тултип")
                active_ok = page.evaluate(
                    "() => !!(document.activeElement && document.activeElement.classList.contains('help-tip'))"
                )
                if not active_ok:
                    problems.append("после Escape фокус не вернулся на кнопку «?»")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"focus/Escape: {type(exc).__name__}: {exc}")

        # section-guide: во всех ключевых секциях, без open, ≥2 пунктов, клик раскрывает.
        guides_total = page.locator("details.section-guide").count()
        if guides_total < 6:
            problems.append(f"details.section-guide меньше 6: {guides_total}")
        for tab in tabs:
            if tab != "new":
                tab_nav(page, tab)
            page.wait_for_timeout(250)
            info = page.evaluate(
                """(tab) => {
                  const sec = document.querySelector('#section-' + tab);
                  if (!sec) return {noSection: true};
                  const guides = Array.from(sec.querySelectorAll('details.section-guide'));
                  const visible = guides.filter(g => {
                    const r = g.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                  });
                  return {
                    total: guides.length, visible: visible.length,
                    opened: visible.filter(g => g.open).map(g => ((g.querySelector('summary') || {}).textContent || '').trim()),
                    items: visible.map(g => g.querySelectorAll('li').length),
                  };
                }""",
                tab,
            )
            if info.get("noSection"):
                problems.append(f"секция #section-{tab} не найдена")
                continue
            if int(info.get("visible") or 0) < 1:
                problems.append(f"в разделе «{tab}» нет видимого details.section-guide")
                continue
            if info.get("opened"):
                problems.append(f"в разделе «{tab}» section-guide открыт по умолчанию: {info['opened'][:2]}")
            short_items = [n for n in (info.get("items") or []) if int(n) < 2]
            if short_items:
                problems.append(f"в разделе «{tab}» в section-guide меньше 2 пунктов: {short_items}")
            # Клик по summary раскрывает.
            try:
                sec = page.locator(f"#section-{tab}").first
                summary = sec.locator("details.section-guide summary").first
                if summary.count():
                    summary.click()
                    page.wait_for_timeout(200)
                    opened = sec.evaluate(
                        "(s) => { const d = s.querySelector('details.section-guide'); return !!(d && d.open); }"
                    )
                    if not opened:
                        problems.append(f"в разделе «{tab}» клик по summary не раскрывает section-guide")
                    if tab == "new":
                        shot(page, screenshots_dir, "ai-ux-help-guide-1280-dark.png")
                    summary.click()
                    page.wait_for_timeout(120)
            except Exception as exc:  # noqa: BLE001
                problems.append(f"section-guide ({tab}): {type(exc).__name__}: {exc}")

        # ---- 380×844 (touch): tap открывает, клик вне закрывает, нет скролла ----
        m_ctx, m_page = make_context(browser, sid + "-mobile", width=380, height=844,
                                     color_scheme="dark", touch=True, mobile=True)
        try:
            goto_app(m_page, app_url)
            overflow = m_page.evaluate(
                "() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})"
            )
            if int(overflow["sw"]) > int(overflow["iw"]) + 1:
                problems.append(f"380px: горизонтальный скролл new ({overflow['sw']} > {overflow['iw']})")
            m_tip = locator_first(m_page, [".help-tip"], visible=True)
            if m_tip is None:
                problems.append("380px: нет видимой .help-tip на «Новом промпте»")
            else:
                try:
                    m_tip.tap()
                    m_page.wait_for_timeout(260)
                    st = _wait_tooltip_open(m_page, 1800)
                    if not st.get("visible"):
                        problems.append("380px: tap по «?» не открыл тултип")
                    else:
                        for g in _check_tooltip_geometry(st):
                            problems.append(f"380px: {g}")
                        shot(m_page, screenshots_dir, "ai-ux-help-tooltip-380-dark.png")
                        m_page.mouse.click(3, 3)
                        if not _wait_tooltip_closed(m_page, 1800):
                            problems.append("380px: клик вне не закрыл тултип")
                except Exception as exc:  # noqa: BLE001
                    problems.append(f"380px tap: {type(exc).__name__}: {exc}")
            tab_nav(m_page, "providers")
            m_page.wait_for_timeout(350)
            overflow2 = m_page.evaluate(
                "() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})"
            )
            if int(overflow2["sw"]) > int(overflow2["iw"]) + 1:
                problems.append(f"380px: горизонтальный скролл providers ({overflow2['sw']} > {overflow2['iw']})")
            tab_nav(m_page, "new")
            m_page.wait_for_timeout(200)
            shot(m_page, screenshots_dir, "ai-ux-help-380-dark.png")
        finally:
            try:
                m_ctx.close()
            except Exception:
                pass
        finish(
            sid, name, problems,
            f"help-tip: {len(tips_seen)} ({len(unique_texts)} уникальных), tooltip-проверок {tooltip_checks}; "
            f"section-guide: {guides_total}; 380px без скролла",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 6: чистота (внешние запросы, storage, ключ, pageerror) + темы/скрины
# ---------------------------------------------------------------------------

def scenario_6(browser, app_url: str, screenshots_dir: Path) -> None:
    sid = "S6"
    name = "Чистота: запросы только 127.0.0.1, storage пуст, ключа нет в DOM, 0 pageerror; темы/скрины"
    problems: list[str] = []
    context, page = make_context(browser, sid, color_scheme="dark")
    try:
        goto_app(page, app_url)
        tabs = ["new", "prompt", "history", "providers", "chains"]
        for tab in tabs:
            if tab != "new":
                tab_nav(page, tab)
            page.wait_for_timeout(220)
            storage = page.evaluate(
                "() => ({ls: localStorage.length, ss: sessionStorage.length})"
            )
            if int(storage["ls"]) != 0:
                problems.append(f"localStorage не пуст на вкладке «{tab}»: {storage['ls']}")
            if int(storage["ss"]) != 0:
                problems.append(f"sessionStorage не пуст на вкладке «{tab}»: {storage['ss']}")
            html = page.content()
            if TEST_KEY in html:
                problems.append(f"тестовый ключ найден в DOM на вкладке «{tab}»")
        tab_nav(page, "new")
        page.wait_for_timeout(250)

        # Внешние запросы (за весь прогон).
        external: list[str] = []
        total_requests = 0
        for item in REQUESTS:
            url = str(item.get("url") or "")
            total_requests += 1
            if url.startswith(("data:", "blob:", "about:", "chrome:", "chrome-extension:")):
                continue
            if url.startswith(("http://", "https://", "ws://", "wss://")):
                host = (urllib.parse.urlparse(url).hostname or "").lower()
                if host not in ("127.0.0.1", "localhost"):
                    external.append(url[:160])
        if external:
            problems.append(f"внешние запросы ({len(external)}): {external[:3]}")
        # pageerror — 0 за весь прогон.
        if PAGE_ERRORS:
            problems.append(
                f"pageerror: {len(PAGE_ERRORS)} — "
                + "; ".join(f"{e['scenario']}:{e['message']}" for e in PAGE_ERRORS[:3])
            )
        # Скриншоты тем 1280.
        theme_ok = True
        if not set_theme(page, "dark"):
            theme_ok = False
        page.wait_for_timeout(250)
        shot(page, screenshots_dir, "ai-ux-state-1280-dark.png")
        if not set_theme(page, "light"):
            theme_ok = False
        page.wait_for_timeout(250)
        shot(page, screenshots_dir, "ai-ux-state-1280-light.png")
        if not set_theme(page, "system"):
            theme_ok = False
        page.emulate_media(color_scheme="dark")
        page.wait_for_timeout(350)
        sys_dark = page.evaluate(
            "() => document.documentElement.getAttribute('data-theme')"
        )
        if sys_dark != "dark":
            problems.append(f"тема «Как в системе» + color_scheme=dark дала data-theme={sys_dark!r}")
        shot(page, screenshots_dir, "ai-ux-state-1280-system-dark.png")
        if not theme_ok:
            problems.append("не все кнопки переключения темы найдены/кликабельны")
        # 380×844: темы + отсутствие горизонтального скролла.
        for scheme, name_shot in (("dark", "ai-ux-state-380-dark.png"),
                                  ("light", "ai-ux-state-380-light.png")):
            m_ctx, m_page = make_context(browser, sid + "-380-" + scheme, width=380, height=844,
                                         color_scheme=scheme)
            try:
                goto_app(m_page, app_url)
                overflow = m_page.evaluate(
                    "() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})"
                )
                if int(overflow["sw"]) > int(overflow["iw"]) + 1:
                    problems.append(
                        f"380px ({scheme}): горизонтальный скролл ({overflow['sw']} > {overflow['iw']})"
                    )
                shot(m_page, screenshots_dir, name_shot)
                storage = m_page.evaluate(
                    "() => ({ls: localStorage.length, ss: sessionStorage.length})"
                )
                if int(storage["ls"]) != 0 or int(storage["ss"]) != 0:
                    problems.append(f"380px ({scheme}): storage не пуст: {storage}")
                if TEST_KEY in m_page.content():
                    problems.append(f"380px ({scheme}): тестовый ключ найден в DOM")
            finally:
                try:
                    m_ctx.close()
                except Exception:
                    pass
        finish(
            sid, name, problems,
            f"запросов {total_requests}, внешних 0; localStorage/sessionStorage = 0; "
            f"ключа в DOM нет; pageerror 0; скриншоты dark/light/system-dark 1280/380",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# UI-раннер
# ---------------------------------------------------------------------------

def run_ui(args: argparse.Namespace, app_url: str, mock_url: str, mock_base: str,
           screenshots_dir: Path) -> None:
    global STRICT_UI
    STRICT_UI = bool(args.strict_ui)
    loaded = _load_playwright()
    if loaded is None:
        if STRICT_UI:
            record("UI", "Playwright (Python sync API)", "FAIL", _PLAYWRIGHT_IMPORT_ERROR)
        else:
            record("UI", "Playwright (Python sync API)", "SKIP", _PLAYWRIGHT_IMPORT_ERROR)
        return
    sync_playwright, _PWTimeout = loaded
    only = {s.strip().upper() for s in (args.only or "").split(",") if s.strip()}

    def wanted(sid: str) -> bool:
        if not only:
            return True
        return sid in only

    try:
        with sync_playwright() as playwright:
            browser = None
            channel = ""
            launch_errors: list[str] = []
            for candidate in ("chrome", "msedge"):
                try:
                    browser = playwright.chromium.launch(
                        channel=candidate, headless=not args.headed
                    )
                    channel = candidate
                    break
                except Exception as exc:  # noqa: BLE001
                    launch_errors.append(f"{candidate}: {str(exc)[:160]}")
            if browser is None:
                record("UI", "Браузер Chrome/Edge", "FAIL",
                       "не удалось запустить: " + "; ".join(launch_errors))
                return
            record("UI", f"Playwright (Python) + {channel}", "PASS",
                   f"реальный браузер запущен; playwright: {Path(str(getattr(sys.modules.get('playwright'), '__file__', '?'))).parent}")
            try:
                scenarios = [
                    ("S1", lambda: scenario_1(browser, app_url, mock_url, screenshots_dir)),
                    ("S2", lambda: scenario_2(browser, app_url, mock_base, mock_url, screenshots_dir)),
                    ("S3", lambda: scenario_3(browser, app_url, mock_url, screenshots_dir)),
                    ("S4", lambda: scenario_4(browser, app_url, mock_url, screenshots_dir)),
                    ("S5", lambda: scenario_5(browser, app_url, screenshots_dir)),
                    ("S6", lambda: scenario_6(browser, app_url, screenshots_dir)),
                ]
                for sid, runner in scenarios:
                    if not wanted(sid):
                        continue
                    try:
                        runner()
                    except Exception as exc:  # noqa: BLE001
                        record(sid, sid, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
            finally:
                try:
                    browser.close()
                except Exception:
                    pass
    except Exception as exc:  # noqa: BLE001
        record("UI", "Playwright", "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="AI-UX E2E: model-first поток «сырьё → промпт через ИИ-модель» (mock + Playwright).",
    )
    parser.add_argument("--smoke", action="store_true",
                        help="только smoke (mock + локальный инстанс + API), без браузера")
    parser.add_argument("--strict-ui", action="store_true",
                        help="отсутствие новых селекторов/подсказок = FAIL (после интеграции UI)")
    parser.add_argument("--only", default="",
                        help="список UI-сценариев через запятую (например S1,S3,S6)")
    parser.add_argument("--headed", action="store_true", help="показывать окно браузера")
    parser.add_argument("--keep-tmp", action="store_true", help="не удалять временный каталог")
    parser.add_argument("--screenshots-dir", default=str(DEFAULT_SCREENSHOTS),
                        help="куда сохранять скриншоты (по умолчанию docs/assets/screenshots)")
    parser.add_argument("--mock-delay-ms", type=int, default=180,
                        help="задержка mock /chat/completions в мс (150–250 для UI; по умолчанию 180)")
    return parser


def _configure_stdio() -> None:
    """UTF-8 вывод без падений на Windows-консоли (cp1251/cp866)."""
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: Optional[list[str]] = None) -> int:
    _configure_stdio()
    args = build_parser().parse_args(argv)
    args.screenshots_dir = Path(args.screenshots_dir)

    if not MOCK_SCRIPT.is_file():
        print(f"Ошибка: не найден {MOCK_SCRIPT}", file=sys.stderr)
        return 2

    TMP_ROOT.mkdir(parents=True, exist_ok=True)
    run_root = TMP_ROOT / ("ai_ux_" + uuid.uuid4().hex[:8])
    data_dir = run_root / "data"
    screenshots_dir = args.screenshots_dir
    screenshots_dir.mkdir(parents=True, exist_ok=True)

    mock_port = free_port()
    app_port = free_port()
    while app_port == mock_port:
        app_port = free_port()
    mock_url = f"http://127.0.0.1:{mock_port}"
    mock_base = f"{mock_url}/v1"
    app_url = f"http://127.0.0.1:{app_port}"

    mock_proc: Optional[subprocess.Popen] = None
    studio_proc: Optional[subprocess.Popen] = None
    log_mock = None
    log_studio = None
    exit_code = 0
    try:
        run_root.mkdir(parents=True, exist_ok=True)
        data_dir.mkdir(parents=True, exist_ok=True)
        log_mock_path = run_root / "mock.log"
        log_studio_path = run_root / "studio.log"
        log_mock = open(log_mock_path, "w", encoding="utf-8", errors="replace")
        log_studio = open(log_studio_path, "w", encoding="utf-8", errors="replace")

        # --- mock OpenAI ---
        mock_proc = subprocess.Popen(
            [sys.executable, str(MOCK_SCRIPT), "--port", str(mock_port),
             "--delay-ms", str(args.mock_delay_ms)],
            stdout=log_mock, stderr=subprocess.STDOUT, cwd=str(ROOT),
        )
        mock_ready = wait_until(
            lambda: http_request(mock_url + "/health", timeout=2)[0] == 200, 20.0
        )
        if not mock_ready:
            record("SETUP-1", "mock-сервер запущен", "FAIL",
                   f"не отвечает /health на {mock_url} (лог: {log_mock_path})")
            return 1
        record("SETUP-1", "mock-сервер запущен", "PASS", f"{mock_url} (delay={args.mock_delay_ms}ms)")

        # --- GEPA Studio ---
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        for var in (
            "GEPA_STUDIO_AUTH_USER", "GEPA_STUDIO_AUTH_PASSWORD_HASH",
            "GEPA_STUDIO_SESSION_SECRET", "GEPA_STUDIO_ENABLE_LIVE",
            "GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY",
        ):
            env.pop(var, None)
        studio_cmd = [
            sys.executable, "-m", "gepa_studio.app",
            "--port", str(app_port),
            "--enable-live",
            "--data-dir", str(data_dir),
            "--secret-store", "file",
        ]
        studio_proc = subprocess.Popen(
            studio_cmd, stdout=log_studio, stderr=subprocess.STDOUT,
            cwd=str(ROOT), env=env,
        )
        studio_ready = wait_until(
            lambda: http_json(app_url + "/api/state", timeout=2)[0] == 200, 40.0
        )
        if not studio_ready:
            record("SETUP-2", "GEPA Studio запущен", "FAIL",
                   f"не отвечает /api/state на {app_url} (лог: {log_studio_path})")
            return 1
        record("SETUP-2", "GEPA Studio запущен", "PASS",
               f"{app_url} (data-dir: {data_dir})")

        # --- smoke (mock + инстанс + API) ---
        print("=== Smoke ===", flush=True)
        run_smoke(mock_url, mock_base, app_url)

        if args.smoke:
            record("UI", "Playwright UI-сценарии", "SKIP", "запуск с --smoke (только smoke/API)")
        else:
            # Подключаем mock как провайдера (API) для UI-сценариев.
            st, saved = create_connection(app_url, mock_base, name="Mock E2E (ai-ux)")
            conn_id = None
            if st == 200 and isinstance(saved, dict):
                conn_id = (saved.get("connection") or {}).get("id")
            if not conn_id:
                record("SETUP-4", "Подключение mock для UI", "FAIL",
                       f"/api/connections/save → {st}: {json.dumps(saved, ensure_ascii=False)[:200]}")
            else:
                record("SETUP-4", "Подключение mock для UI", "PASS",
                       f"connection_id={conn_id}; primary={MODEL_PRICED}; "
                       f"модели: {MODEL_PRICED} (цена 0.5/1.5), {MODEL_ZAI} (без цены), {MODEL_CODESTRAL} (без цены)")
                print("=== UI (Playwright Python) ===", flush=True)
                run_ui(args, app_url, mock_url, mock_base, screenshots_dir)
    except KeyboardInterrupt:
        record("RUN", "Прерывание", "FAIL", "остановлено пользователем (Ctrl+C)")
    finally:
        terminate(studio_proc)
        terminate(mock_proc)
        wait_until(lambda: not port_open(app_port) and not port_open(mock_port), 3.0)
        stopped = True
        notes: list[str] = []
        for label, proc in (("studio", studio_proc), ("mock", mock_proc)):
            if proc is not None and proc.poll() is None:
                stopped = False
                notes.append(f"{label} ещё жив")
        if port_open(app_port):
            stopped = False
            notes.append(f"порт студии {app_port} слушается")
        if port_open(mock_port):
            stopped = False
            notes.append(f"порт mock {mock_port} слушается")
        record(
            "SETUP-3", "Дочерние процессы погашены в finally",
            "PASS" if stopped else "FAIL",
            "; ".join(notes) or "studio и mock остановлены, порты свободны",
        )
        try:
            if log_mock is not None:
                log_mock.close()
            if log_studio is not None:
                log_studio.close()
        except Exception:
            pass
        if not args.keep_tmp:
            try:
                # Убираем ТОЛЬКО собственный временный каталог под .bb/tmp/fleet-ai.
                if str(run_root.resolve()).startswith(str(TMP_ROOT.resolve())):
                    shutil.rmtree(run_root, ignore_errors=True)
            except Exception:
                pass
        else:
            print(f"[tmp] сохранено: {run_root}", flush=True)

    passed = sum(1 for r in RECORDS if r["status"] == "PASS")
    failed = [r for r in RECORDS if r["status"] == "FAIL"]
    skipped = [r for r in RECORDS if r["status"] == "SKIP"]
    print("\n=== ИТОГ ===", flush=True)
    print(f"PASS: {passed} | FAIL: {len(failed)} | SKIP: {len(skipped)}", flush=True)
    for r in failed:
        print(f"  FAIL {r['id']} {r['name']} — {r['message']}", flush=True)
    for r in skipped:
        print(f"  SKIP {r['id']} {r['name']} — {r['message']}", flush=True)
    exit_code = 1 if failed else 0
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
