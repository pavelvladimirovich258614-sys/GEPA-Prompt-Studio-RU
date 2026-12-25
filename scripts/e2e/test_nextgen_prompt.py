#!/usr/bin/env python
"""Next-gen E2E: двухпроходный промпт, ACE-улучшение, версии, «Проверка
промпта», цепочки-чаты, обводки кнопок и темы.

Что поднимает скрипт
--------------------
1. ``scripts/e2e/mock_openai.py`` на свободном порту 127.0.0.1 — детерминированная
   «модель» с режимами по содержимому сообщений:
   * черновик 1-го прохода — маркеры ``MOCK_LLM_TAILORED_PROMPT`` +
     ``MOCK_DRAFT_SEED``;
   * самокритика 2-го прохода (в сообщении уже есть ``MOCK_DRAFT_SEED``) —
     маркеры ``MOCK_LLM_TAILORED_PROMPT`` + ``MOCK_CRITIQUE_FINAL`` БЕЗ
     ``MOCK_DRAFT_SEED``;
   * ACE-улучшение — ``MOCK_LLM_IMPROVED_V2`` + ``MOCK_ACE_IMPROVED``, с
     сохранёнными токенами (``chat_id``) и эхом ``improve_note``;
   * ``FAIL_ONCE_TEST`` в сообщении — первый вызов HTTP 500, повторный — норма;
   * ``zai-glm-5-3-flash`` — chunked content (thinking + text).
   Служебные endpoint'ы: ``GET /__mock/stats`` (``chat_calls``, ``total_calls``,
   ``last_user_messages``, ``calls_log``) и ``POST /__mock/reset``.
2. Локальный GEPA Studio (``python -m gepa_studio.app``) на своём порту с
   ВРЕМЕННЫМ ``--data-dir`` под ``.bb/tmp/fleet-next/`` и флагами
   ``--enable-live --secret-store file``. Реальные ключи не используются:
   в API уходит только тестовый ``test-secret-key-123`` (локальный mock).
   Подключение к mock создаётся с ``max_retries: 0`` — чтобы намеренная
   ошибка ``FAIL_ONCE_TEST`` гарантированно валила шаг цепочки с первой
   попытки (без tenacity-повторов внутри одного логического вызова).
3. Smoke (без браузера, всегда): mock health, расширенный ``/__mock/stats``,
   ``POST /__mock/reset``, ``FAIL_ONCE_TEST`` (500 → 200 → reset → снова 500).

UI-сценарии (Playwright Python, реальный Chrome → fallback Edge)
----------------------------------------------------------------
  UI-NO-EXAMPLES                          NG1
  AI-PRO-DEFAULT-2PASS                    NG2
  AI-FAST-1PASS                           NG3
  AI-ACE-IMPROVE                          NG4
  VERSIONS-MOVED-NO-ERROR                 NG5
  EXPERIMENTS-SIMPLIFIED                  NG6
  CHAINS-CHAT-WORKSPACE-FROM-PROMPT       NG7
  CHAINS-PERSIST-AND-RESUME-ADD-EXISTING  NG8
  BUTTON-OUTLINES-AND-THEMES              NG9

Скриншоты — в ``docs/assets/screenshots/`` с префиксом ``nextgen-`` (чужие
файлы не удаляются). Временные файлы — только ``.bb/tmp/fleet-next/nextgen_<hex>/``.
Все дочерние процессы (mock, студия, браузер) гасятся в ``finally``.

Запуск::

    ./.venv/Scripts/python.exe scripts/e2e/test_nextgen_prompt.py --smoke
    ./.venv/Scripts/python.exe scripts/e2e/test_nextgen_prompt.py --strict-ui
    ./.venv/Scripts/python.exe scripts/e2e/test_nextgen_prompt.py --only NG2,NG3
    ./.venv/Scripts/python.exe scripts/e2e/test_nextgen_prompt.py --headed --keep-tmp

Playwright Python в ``.venv`` проекта может отсутствовать — скрипт сам
подхватывает глобальный ``site-packages`` с ``playwright`` (как
``test_ai_ux.py``) или путь из ``GEPA_PLAYWRIGHT_SITE``.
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
TMP_ROOT = ROOT / ".bb" / "tmp" / "fleet-next"
DEFAULT_SCREENSHOTS = ROOT / "docs" / "assets" / "screenshots"

TEST_KEY = "test-secret-key-123"
TASK_TELEGRAM = "Инвентаризация папок Telegram через MCP, не дублировать чаты по chat_id"
TASK_SECOND = "Собери сводную таблицу по папкам Telegram: название, количество чатов, последняя активность"
UNIQUE_TOKEN = "chat_id"
CHAIN_TITLE = "Сбор папок Telegram — диалог"
STEP2_INSTRUCTION = "Проверь итоговую таблицу на дубликаты по chat_id и выведи сводку"
IMPROVE_NOTE = "Добавь сортировку по активности и лимит 500 строк"

MOCK_TAILORED_MARKER = "MOCK_LLM_TAILORED_PROMPT"
MOCK_IMPROVED_MARKER = "MOCK_LLM_IMPROVED_V2"
MOCK_DRAFT_SEED = "MOCK_DRAFT_SEED"
MOCK_CRITIQUE_FINAL = "MOCK_CRITIQUE_FINAL"
MOCK_ACE_IMPROVED = "MOCK_ACE_IMPROVED"
MOCK_THINKING_MARKER = "MOCK_LLM_THINKING_SHOULD_NOT_LEAK"
FAIL_ONCE_MARKER = "FAIL_ONCE_TEST"
MOCK_GENERIC_ANSWER = "Тестовый ответ локальной модели (mock): готово."

MODEL_PRICED = "priced-model-1"
MODEL_ZAI = "zai-glm-5-3-flash"

#: (id сценария, короткий алиас, функция) — порядок важен: сценарии
#: накапливают состояние в общем data-dir (подключение, цена модели,
#: цепочка «Сбор папок Telegram — диалог»).
SCENARIOS: list[tuple[str, str, str]] = [
    ("UI-NO-EXAMPLES", "NG1", "ui_no_examples"),
    ("AI-PRO-DEFAULT-2PASS", "NG2", "pro_default_2pass"),
    ("AI-FAST-1PASS", "NG3", "fast_1pass"),
    ("AI-ACE-IMPROVE", "NG4", "ace_improve"),
    ("VERSIONS-MOVED-NO-ERROR", "NG5", "versions_moved_no_error"),
    ("EXPERIMENTS-SIMPLIFIED", "NG6", "experiments_simplified"),
    ("CHAINS-CHAT-WORKSPACE-FROM-PROMPT", "NG7", "chains_open_from_prompt"),
    ("CHAINS-PERSIST-AND-RESUME-ADD-EXISTING", "NG8", "chains_persist_resume_add_existing"),
    ("BUTTON-OUTLINES-AND-THEMES", "NG9", "buttons_outlines_and_themes"),
]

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


def finish(rid: str, name: str, problems: list[str], ok_note: str) -> None:
    if problems:
        record(rid, name, "FAIL", "; ".join(problems)[:1800])
    else:
        record(rid, name, "PASS", ok_note)


# ---------------------------------------------------------------------------
# HTTP (stdlib)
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
    return {"X-Studio-Request": "1"}


# ---------------------------------------------------------------------------
# Mock helpers: stats / reset / calls_log
# ---------------------------------------------------------------------------

_EMPTY_STATS: dict[str, Any] = {
    "chat_calls": 0,
    "total_calls": 0,
    "last_user_messages": [],
    "calls_log": [],
}


def mock_stats(mock_url: str) -> dict[str, Any]:
    """Полный снимок /__mock/stats (сохраняя стабильную форму ключей)."""
    try:
        st, body = http_json(mock_url + "/__mock/stats", timeout=5)
    except Exception:
        return dict(_EMPTY_STATS)
    if st != 200 or not isinstance(body, dict):
        return dict(_EMPTY_STATS)
    return {
        "chat_calls": int(body.get("chat_calls") or 0),
        "total_calls": int(body.get("total_calls") or body.get("chat_calls") or 0),
        "last_user_messages": list(body.get("last_user_messages") or []),
        "calls_log": list(body.get("calls_log") or []),
    }


def mock_reset(mock_url: str) -> dict[str, Any]:
    """POST /__mock/reset: обнулить счётчики/логи/fail-once состояние."""
    try:
        st, body = http_json(
            mock_url + "/__mock/reset", method="POST", payload={}, timeout=5
        )
    except Exception:
        return mock_stats(mock_url)
    if st != 200 or not isinstance(body, dict):
        return mock_stats(mock_url)
    return mock_stats(mock_url)


def _content_to_text(content: Any) -> str:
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


def call_messages_text(entry: Any) -> str:
    """Склеить текст всех messages одного вызова из calls_log."""
    if not isinstance(entry, dict):
        return ""
    messages = entry.get("messages")
    if not isinstance(messages, list):
        return ""
    parts: list[str] = []
    for message in messages:
        if isinstance(message, dict):
            parts.append(_content_to_text(message.get("content")))
    return "\n".join(part for part in parts if part)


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
# Подключение к mock через API студии
# ---------------------------------------------------------------------------

def connection_payload(mock_base: str, *, name: str = "Mock E2E (nextgen)") -> dict[str, Any]:
    return {
        "name": name,
        "base_url": mock_base,
        "provider": "custom",
        "auth_type": "bearer",
        "default_model": MODEL_PRICED,
        "primary_model_id": MODEL_PRICED,
        "api_key": TEST_KEY,
        # 0 повторов: намеренная ошибка FAIL_ONCE_TEST валит шаг цепочки
        # с первой попытки (иначе tenacity повторит и «съест» сбой).
        "max_retries": 0,
        "timeout_seconds": 30,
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
                "model_id": "codestral-2508",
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


# ---------------------------------------------------------------------------
# Smoke (без браузера): проверка инфраструктуры mock
# ---------------------------------------------------------------------------

def run_smoke(mock_url: str) -> None:
    """Проверка самого mock: stats/reset/fail-once (не трогает app)."""
    auth = {"Authorization": f"Bearer {TEST_KEY}"}

    st, health = http_json(mock_url + "/health", timeout=5)
    check(
        "SMOKE-1", "mock отвечает /health",
        st == 200 and isinstance(health, dict) and health.get("ok") is True,
        f"status={st}",
    )

    stats = mock_stats(mock_url)
    has_fields = (
        isinstance(stats.get("calls_log"), list)
        and "total_calls" in stats
        and stats.get("total_calls") == stats.get("chat_calls")
    )
    check(
        "SMOKE-2", "GET /__mock/stats содержит total_calls и calls_log рядом со старыми полями",
        has_fields,
        f"chat_calls={stats.get('chat_calls')}; total_calls={stats.get('total_calls')}; "
        f"calls_log={len(stats.get('calls_log') or [])}",
    )

    # --- reset -----------------------------------------------------------
    reset_stats = mock_reset(mock_url)
    after_reset_ok = (
        reset_stats.get("chat_calls") == 0
        and reset_stats.get("total_calls") == 0
        and reset_stats.get("calls_log") == []
        and reset_stats.get("last_user_messages") == []
    )

    # --- FAIL_ONCE_TEST: 500 -> 200; reset снова возвращает 500 ----------
    def chat(marker_text: str) -> tuple[int, Any]:
        return http_json(
            mock_url + "/v1/chat/completions",
            method="POST",
            payload={
                "model": MODEL_PRICED,
                "messages": [{"role": "user", "content": marker_text}],
            },
            headers=auth,
            timeout=10,
        )

    st1, body1 = chat("Шаг проверки: FAIL_ONCE_TEST срабатывает один раз")
    st2, body2 = chat("Шаг проверки: FAIL_ONCE_TEST срабатывает один раз")
    fail_once_ok = st1 == 500 and st2 == 200 and isinstance(body2, dict)
    mid = mock_stats(mock_url)
    logged_ok = (
        mid.get("chat_calls") == 2
        and len(mid.get("calls_log") or []) == 2
        and isinstance((mid.get("calls_log") or [{}])[0], dict)
        and "messages" in (mid.get("calls_log") or [{}])[0]
    )
    again = mock_reset(mock_url)
    st3, _ = chat("Шаг проверки: FAIL_ONCE_TEST после reset")
    st4, _ = chat("Шаг проверки: FAIL_ONCE_TEST после reset")
    fail_once_reset_ok = st3 == 500 and st4 == 200 and again.get("chat_calls") == 0

    check(
        "SMOKE-3", "FAIL_ONCE_TEST: 500 → 200; POST /__mock/reset обнуляет счётчики, calls_log и состояние сбоя",
        after_reset_ok and fail_once_ok and logged_ok and fail_once_reset_ok,
        f"reset={after_reset_ok}; fail_once={st1}->{st2}; calls_log={len(mid.get('calls_log') or [])}; "
        f"после reset={st3}->{st4}",
    )
    mock_reset(mock_url)


# ---------------------------------------------------------------------------
# Playwright Python: ленивый импорт (как в test_ai_ux.py)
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
    for argv in (
        ["py", "-3", "-c", "import site; print(site.getsitepackages()[0])"],
        ["python", "-c", "import site; print(site.getsitepackages()[0])"],
    ):
        try:
            proc = subprocess.run(argv, capture_output=True, text=True, timeout=8)
            line = (proc.stdout or "").strip().splitlines()
            if proc.returncode == 0 and line and line[0]:
                cands.append(line[0])
        except Exception:
            pass
    seen: set[str] = set()
    result: list[str] = []
    for cand in cands:
        if not cand or cand in seen:
            continue
        seen.add(cand)
        result.append(cand)
    return result


def _load_playwright():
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
    "improve_btn": ['[data-testid="prompt-improve-btn"]'],
    "improve_note": ['[data-testid="improve-note"]'],
    "send_to_chain": ['[data-testid="send-to-chain"]'],
    "chain_target_panel": ['[data-testid="chain-target-panel"]'],
    "chain_target_confirm": ['[data-testid="chain-target-confirm"]'],
    "active_model_badge": ['[data-testid="active-model-badge"]', ".model-indicator"],
}

#: Глобальные сборщики (наполняются из page.on(...) в make_context).
PAGE_ERRORS: list[dict[str, str]] = []
CONSOLE_ERRORS: list[dict[str, str]] = []
REQUESTS: list[dict[str, str]] = []
PROMPT_REQUESTS: list[dict[str, Any]] = []


def locator_first(page, selectors: list[str], *, visible: bool = False):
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


def scenario_pageerrors(scenario: str) -> list[dict[str, str]]:
    return [e for e in PAGE_ERRORS if e.get("scenario") == scenario]


def goto_app(page, app_url: str) -> None:
    page.goto(app_url + "/", wait_until="domcontentloaded", timeout=30000)
    page.wait_for_timeout(450)


def shot(page, screenshots_dir: Path, filename: str) -> bool:
    try:
        screenshots_dir.mkdir(parents=True, exist_ok=True)
        page.screenshot(path=str(screenshots_dir / filename), full_page=True)
        return True
    except Exception:
        return False


def is_visible(page, selector: str) -> bool:
    """Playwright-видимость элемента (учитывает закрытые <details>)."""
    try:
        loc = page.locator(selector).first
        return bool(loc.count() and loc.is_visible())
    except Exception:
        return False


def body_snippet(page) -> str:
    try:
        return str(page.evaluate(
            "() => (document.body.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 300)"
        ))
    except Exception:
        return ""


def visible_text_present(page, text: str, containers: Optional[list[str]] = None) -> bool:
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
                page.wait_for_timeout(340)
                return True
        except Exception:
            continue
    return False


def new_ui_ready(page) -> tuple[bool, str]:
    select_loc = locator_first(page, SEL["model_select"], visible=True)
    if select_loc is None:
        return False, "нет видимого селектора модели [data-testid=\"prompt-model-select\"]"
    button_loc = locator_first(page, SEL["generate_btn"], visible=True)
    if button_loc is None:
        return False, "нет видимой кнопки [data-testid=\"generate-ai-btn\"]"
    input_loc = locator_first(page, SEL["task_input"], visible=True)
    if input_loc is None:
        return False, "нет видимого поля сырья [data-testid=\"task-input\"]"
    return True, ""


def select_model(page, model_id: str, timeout_ms: int = 15000) -> dict[str, Any]:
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


def selected_quality(page) -> str:
    try:
        return str(page.evaluate(
            """() => {
              const el = document.querySelector('input[name="prompt-quality"]:checked');
              return el ? el.value : '';
            }"""
        ))
    except Exception:
        return ""


def select_quality(page, value: str) -> bool:
    """Выбрать «Глубину создания промпта» (pro | fast)."""
    for selector in (
        f'[data-testid="quality-{value}"]',
        f'input[name="prompt-quality"][value="{value}"]',
    ):
        loc = page.locator(selector).first
        try:
            if not loc.count():
                continue
            try:
                loc.check(force=True)
            except Exception:
                loc.evaluate(
                    "(el) => { el.click(); el.dispatchEvent(new Event('change', {bubbles: true})); }"
                )
            page.wait_for_timeout(220)
            if selected_quality(page) == value:
                return True
        except Exception:
            continue
    return selected_quality(page) == value


def _fill_price_card(page) -> bool:
    card = locator_first(page, SEL["price_card"], visible=True)
    if card is None:
        return False
    in_loc = card.locator('[data-testid="price-input-in"]').first
    out_loc = card.locator('[data-testid="price-input-out"]').first
    if in_loc.count() and out_loc.count():
        in_loc.fill("0.5")
        out_loc.fill("1.5")
        return True
    fields = card.locator('input[type="number"], input[inputmode="decimal"], input')
    if fields.count() >= 2:
        fields.nth(0).fill("0.5")
        fields.nth(1).fill("1.5")
        return True
    return False


def drive_generation(
    page,
    *,
    expect_marker: str,
    absent_marker: Optional[str] = None,
    timeout_ms: int = 50000,
    confirm_plan: bool = True,
) -> tuple[str, str]:
    """После клика «Создать промпт»/«Улучшить»: обработать карточку цены и
    подтверждение плана, дождаться результата с ожидаемым маркером.

    Возвращает (status, text), где status ∈ {"done", "error", "timeout"}.
    """
    deadline = time.time() + timeout_ms / 1000.0
    last_text = ""
    while time.time() < deadline:
        out = locator_first(page, SEL["prompt_output"], visible=True)
        if out is not None:
            try:
                last_text = out.inner_text()
            except Exception:
                last_text = ""
            if expect_marker in last_text and (not absent_marker or absent_marker not in last_text):
                return "done", last_text
        # Карточка неизвестной цены: ввести цену и запустить.
        price_card = locator_first(page, SEL["price_card"], visible=True)
        if price_card is not None:
            if _fill_price_card(page):
                save_btn = locator_first(page, SEL["save_price_run"], visible=True)
                if save_btn is not None:
                    save_btn.click()
                    page.wait_for_timeout(350)
                    continue
        if confirm_plan:
            confirm_btn = locator_first(page, SEL["confirm_paid"], visible=True)
            if confirm_btn is not None:
                try:
                    confirm_btn.click()
                    page.wait_for_timeout(300)
                    continue
                except Exception:
                    pass
        # Явная ошибка на экране «Новый промпт».
        err = page.locator("#new-error")
        try:
            if err.count() and err.first.is_visible():
                txt = err.first.inner_text().strip()
                if txt:
                    return "error", txt
        except Exception:
            pass
        err_card = page.locator('[data-testid="prompt-error-card"]')
        try:
            if err_card.count() and err_card.first.is_visible():
                return "error", err_card.first.inner_text().strip()[:500]
        except Exception:
            pass
        page.wait_for_timeout(160)
    return "timeout", last_text


def generate_prompt(
    page,
    mock_url: str,
    *,
    task: str,
    model: str,
    quality: str,
    expect_marker: str,
    absent_marker: Optional[str] = None,
    reset_stats: bool = True,
) -> dict[str, Any]:
    """Полный цикл «Новый промпт»: качество → модель → сырьё → клик → результат."""
    info: dict[str, Any] = {"problems": []}
    if not select_quality(page, quality):
        info["problems"].append(f"не удалось выбрать качество «{quality}»")
    chosen = select_model(page, model)
    if not chosen.get("ok"):
        info["problems"].append(f"не удалось выбрать модель {model}: {chosen}")
    if not fill_task(page, task):
        info["problems"].append("не заполнилось поле сырья")
    if reset_stats:
        mock_reset(mock_url)
    reqs_before = len(PROMPT_REQUESTS)
    if not click_generate(page):
        info["problems"].append("не нажалась кнопка «Создать промпт»")
    status, text = drive_generation(
        page, expect_marker=expect_marker, absent_marker=absent_marker
    )
    info["status"] = status
    info["text"] = text
    info["stats"] = mock_stats(mock_url)
    info["new_requests"] = PROMPT_REQUESTS[reqs_before:]
    if status != "done":
        info["problems"].append(
            f"результат с {expect_marker} не получен (status={status}): {text[:200] or body_snippet(page)}"
        )
    return info


def _latest_prompt_body(requests: list[dict[str, Any]]) -> dict[str, Any]:
    for item in reversed(requests):
        body = item.get("body")
        if isinstance(body, dict):
            return body
    return {}


def _versions_in_new_list(page) -> list[str]:
    """Версии на экране «Новый промпт»: список в карточке результата или
    перенесённая карточка #versions-card (оба варианта разметки)."""
    def _collect(selector: str) -> list[str]:
        texts: list[str] = []
        loc = page.locator(selector)
        try:
            count = loc.count()
        except Exception:
            count = 0
        for index in range(count):
            try:
                item = loc.nth(index)
                if item.is_visible():
                    texts.append(item.inner_text().strip())
            except Exception:
                continue
        return texts

    texts = _collect('[data-testid="new-versions-list"] [data-testid="prompt-version"]')
    if texts:
        return texts
    return _collect('#versions-card #versions-list [data-testid="version-row"]')


def _wait_new_versions(page, minimum: int, timeout_ms: int = 8000) -> list[str]:
    deadline = time.time() + timeout_ms / 1000.0
    texts: list[str] = []
    while time.time() < deadline:
        texts = _versions_in_new_list(page)
        if len(texts) >= minimum:
            return texts
        page.wait_for_timeout(200)
    return _versions_in_new_list(page)


# ---------------------------------------------------------------------------
# Browser fetch (валидная сессия/куки того же origin; для проверок API из браузера)
# ---------------------------------------------------------------------------

def browser_fetch(page, path: str, *, method: str = "GET", body: Any = None) -> tuple[int, Any]:
    try:
        result = page.evaluate(
            """async ([path, method, body]) => {
              const opts = { method, headers: { 'X-Studio-Request': '1', 'Accept': 'application/json' } };
              if (body !== null && body !== undefined) {
                opts.headers['Content-Type'] = 'application/json';
                opts.body = JSON.stringify(body);
              }
              const resp = await fetch(path, opts);
              let data = null;
              try { data = await resp.json(); } catch (e) { data = null; }
              return { status: resp.status, data };
            }""",
            [path, method, body],
        )
    except Exception as exc:  # noqa: BLE001
        return 0, {"error": f"{type(exc).__name__}: {exc}"}
    return int(result.get("status") or 0), result.get("data")


# ---------------------------------------------------------------------------
# Chain helpers
# ---------------------------------------------------------------------------

def chain_step_selector(page) -> str:
    return str(page.evaluate(
        """() => {
          const sel = ['#chain-steps .chain-step-card', '#chain-steps [data-testid="chain-step-card"]',
                       '#chain-steps .subcard', '#chain-steps > *'];
          for (const s of sel) {
            if (document.querySelectorAll(s).length) return s;
          }
          return '#chain-steps .chain-step-card';
        }"""
    ))


def chain_step_cards(page):
    return page.locator(chain_step_selector(page))


def _step_title_input(card):
    for selector in ('.chain-step-title', 'input[type="text"]'):
        loc = card.locator(selector).first
        try:
            if loc.count():
                return loc
        except Exception:
            continue
    return None


def _step_prompt_input(card):
    for selector in ('textarea.chain-step-prompt', 'textarea'):
        loc = card.locator(selector).first
        try:
            if loc.count():
                return loc
        except Exception:
            continue
    return None


def fill_chain_step(page, index: int, *, prompt_text: Optional[str] = None,
                    title: Optional[str] = None) -> list[str]:
    problems: list[str] = []
    try:
        cards = chain_step_cards(page)
        card = cards.nth(index)
    except Exception as exc:  # noqa: BLE001
        return [f"карточка шага {index + 1} недоступна: {exc}"]
    if prompt_text is not None:
        ta = _step_prompt_input(card)
        if ta is None:
            problems.append(f"шаг {index + 1}: нет textarea инструкции")
        else:
            ta.fill(prompt_text)
            page.wait_for_timeout(150)
    if title is not None:
        ti = _step_title_input(card)
        if ti is not None:
            try:
                if not (ti.input_value() or "").strip():
                    ti.fill(title)
                    page.wait_for_timeout(100)
            except Exception:
                pass
    return problems


def chain_step_texts(page) -> list[str]:
    texts: list[str] = []
    try:
        cards = chain_step_cards(page)
        count = cards.count()
    except Exception:
        return texts
    for index in range(count):
        card = cards.nth(index)
        parts: list[str] = []
        for loc in (card.locator("textarea"), card.locator("input[type='text'], input:not([type])")):
            try:
                for i in range(loc.count()):
                    val = loc.nth(i).input_value()
                    if val:
                        parts.append(val)
            except Exception:
                continue
        texts.append("\n".join(parts))
    return texts


def save_chain(page) -> tuple[bool, str]:
    """Нажать «Сохранить изменения» и дождаться PUT /api/chains/{id} == 200."""
    try:
        with page.expect_response(
            lambda r: "/api/chains/" in r.url and r.request.method == "PUT",
            timeout=15000,
        ) as info:
            page.locator("#btn-chain-save").first.click()
        resp = info.value
        status = resp.status
        try:
            data = resp.json()
        except Exception:
            data = {}
        if status == 200:
            page.wait_for_timeout(300)
            return True, "PUT 200"
        problems = ""
        if isinstance(data, dict):
            problems = str(data.get("problems") or data.get("detail") or "")
        return False, f"PUT {status}: {problems[:300]}"
    except Exception as exc:  # noqa: BLE001
        status_text = ""
        try:
            status_text = page.locator("#chain-run-problems").first.inner_text().strip()[:300]
        except Exception:
            pass
        return False, f"не дождались PUT: {type(exc).__name__}: {exc}; {status_text}"


def ensure_chain_task_model(page, model_id: str = MODEL_PRICED) -> dict[str, Any]:
    """Выбрать модель для шагов цепочки (#chain-task-model), если она пуста.

    По ТЗ форма цепочки сохраняет старые id; если координатор не задал
    дефолт по основной модели, тест выбирает модель явно (как пользователь),
    чтобы проверить сам механизм запуска/продолжения.
    """
    try:
        return page.evaluate(
            """(mid) => {
              const sel = document.querySelector('#chain-task-model');
              if (!sel) return {ok: false, reason: 'нет #chain-task-model'};
              if (sel.value) return {ok: true, already: true, value: sel.value};
              const opts = Array.from(sel.options || []);
              const opt = opts.find(o => !o.disabled && (o.value || '').includes(mid))
                || opts.find(o => !o.disabled && o.value);
              if (!opt) return {ok: false, reason: 'нет доступных опций',
                options: opts.map(o => (o.textContent || '').trim()).slice(0, 10)};
              sel.value = opt.value;
              sel.dispatchEvent(new Event('input', {bubbles: true}));
              sel.dispatchEvent(new Event('change', {bubbles: true}));
              return {ok: true, already: false, value: opt.value, text: (opt.textContent || '').trim()};
            }""",
            model_id,
        )
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "reason": f"{type(exc).__name__}: {exc}"}


def open_chain_in_list(page, chain_id: str, title: str, timeout_ms: int = 8000) -> bool:
    deadline = time.time() + timeout_ms / 1000.0
    selectors = (
        f'.chain-list-item[data-chain-id="{chain_id}"]',
        f'.chain-list-item:has-text("{title}")',
        f'[data-chain-id="{chain_id}"]',
    )
    while time.time() < deadline:
        for selector in selectors:
            loc = page.locator(selector).first
            try:
                if loc.count() and loc.is_visible():
                    loc.click()
                    page.wait_for_timeout(500)
                    return True
            except Exception:
                continue
        page.wait_for_timeout(200)
    return False


def start_chain_run(
    page,
    *,
    action_selector: str,
    timeout_s: float = 75.0,
) -> dict[str, Any]:
    """Нажать кнопку запуска/продолжения цепочки, подтвердить план, дождаться
    терминального статуса через GET /api/runs/{id}."""
    info: dict[str, Any] = {"problems": [], "run": None, "run_id": None}
    problems: list[str] = info["problems"]

    st, data = browser_fetch(page, "/api/runs")
    known = {
        str(item.get("run_id"))
        for item in ((data or {}).get("runs") or [])
        if isinstance(item, dict)
    }

    btn = page.locator(action_selector).first
    if not btn.count() or not btn.is_visible():
        problems.append(f"кнопка {action_selector} не видна")
        return info
    btn.click()

    new_run_id: Optional[str] = None
    confirm_clicked = False
    deadline = time.time() + 10.0

    def _find_new_run() -> Optional[str]:
        st2, d2 = browser_fetch(page, "/api/runs")
        for item in ((d2 or {}).get("runs") or []):
            if isinstance(item, dict):
                rid = str(item.get("run_id") or "")
                if rid and rid not in known:
                    return rid
        return None

    while time.time() < deadline and not new_run_id:
        # Проблемы запуска (валидация/ошибка) — не ждём впустую.
        prob = page.locator("#chain-run-problems")
        try:
            if prob.count() and prob.first.is_visible():
                txt = prob.first.inner_text().strip()
                if txt:
                    problems.append("проблемы запуска: " + txt[:400])
                    return info
        except Exception:
            pass
        # Подтверждение плана (403/409 с planned).
        row = page.locator("#chain-confirm-row")
        try:
            row_visible = row.count() and row.first.is_visible()
        except Exception:
            row_visible = False
        if row_visible and not confirm_clicked:
            chk = page.locator("#chain-confirm-paid").first
            try:
                if chk.count() and not chk.is_checked():
                    chk.check(force=True)
                    page.wait_for_timeout(180)
            except Exception:
                try:
                    chk.evaluate("(el) => { el.checked = true; el.dispatchEvent(new Event('change', {bubbles:true})); }")
                except Exception:
                    pass
            page.wait_for_timeout(150)
            try:
                if not btn.is_disabled():
                    btn.click()
                    confirm_clicked = True
            except Exception as exc:  # noqa: BLE001
                problems.append(f"повторный клик подтверждения не удался: {exc}")
            page.wait_for_timeout(250)
            candidate = _find_new_run()
            if candidate:
                new_run_id = candidate
                break
            continue
        candidate = _find_new_run()
        if candidate:
            new_run_id = candidate
            break
        page.wait_for_timeout(220)

    if not new_run_id:
        new_run_id = _find_new_run()

    if not new_run_id:
        problems.append("запуск не стартовал: новый run_id не появился в /api/runs")
        return info
    info["run_id"] = new_run_id

    final: dict[str, Any] = {}
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        st3, run = browser_fetch(page, f"/api/runs/{new_run_id}")
        if st3 == 200 and isinstance(run, dict):
            final = run
            if run.get("status") not in ("queued", "running"):
                break
        page.wait_for_timeout(320)
    else:
        problems.append(
            f"запуск {new_run_id} не завершился за {timeout_s:.0f}s (статус {final.get('status')!r})"
        )
    info["run"] = final
    return info


def chain_steps_of(run: Any) -> list[dict]:
    if not isinstance(run, dict):
        return []
    chain = run.get("chain")
    if not isinstance(chain, dict):
        return []
    steps = chain.get("steps")
    return [s for s in steps if isinstance(s, dict)] if isinstance(steps, list) else []


# ---------------------------------------------------------------------------
# Сценарий 1: UI-NO-EXAMPLES
# ---------------------------------------------------------------------------

def scenario_ui_no_examples(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "UI-NO-EXAMPLES"
    name = "«Новый промпт» без чипсов примеров; «?» в строке label; короткий hint модели"
    problems: list[str] = []
    context, page = make_context(browser, sid, color_scheme="dark")
    try:
        goto_app(page, app_url)
        set_theme(page, "dark")
        page.wait_for_timeout(250)
        ready, reason = new_ui_ready(page)
        if not ready:
            problems.append(reason)
        # Подсказки «?» монтируются асинхронно (после checkAuthGate/init) —
        # дождаться появления .help-tip в карточке поля задачи.
        for _ in range(40):
            has_tip = page.evaluate(
                """() => {
                  const label = document.querySelector('#request-text-label')
                    || document.querySelector('#section-new label[for=\"request-text\"]');
                  const scope = label ? (label.closest('.field') || label.parentElement) : null;
                  return !!(scope && scope.querySelector('.help-tip'));
                }"""
            )
            if has_tip:
                break
            page.wait_for_timeout(150)
        info = page.evaluate(
            """() => {
              const sec = document.querySelector('#section-new');
              const text = sec ? (sec.innerText || '') : '';
              const visible = (el) => {
                if (!el) return false;
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== 'hidden';
              };
              const chips = Array.from(document.querySelectorAll(
                '#section-new #examples-list, #section-new [data-testid="example-chip"], #section-new .examples-visible, #section-new .chips .chip'
              )).filter(visible);
              const labels = Array.from(document.querySelectorAll('#section-new label'));
              const chipsButtons = Array.from(document.querySelectorAll('#section-new button'))
                .filter(b => visible(b) && /Маркетинговый пост|Навык SKILL|Пост для соцсетей/i.test(b.innerText || ''));
              return {
                text,
                chips_visible: chips.length,
                chip_buttons: chipsButtons.length,
                examples_title_visible: Array.from(document.querySelectorAll('#section-new .examples-title, #section-new #examples-title'))
                  .filter(visible).map(e => (e.innerText || '').trim()),
              };
            }"""
        )
        visible_new_text = str(info.get("text") or "")
        forbidden = ["Примеры:", "Маркетинговый пост", "Навык SKILL.md"]
        for phrase in forbidden:
            if phrase in visible_new_text:
                problems.append(f"на «Новом промпте» виден запрещённый текст «{phrase}»")
        if int(info.get("chips_visible") or 0) > 0:
            problems.append(f"видны чипсы/контейнер примеров: {info.get('chips_visible')}")
        if int(info.get("chip_buttons") or 0) > 0:
            problems.append(f"видны кнопки-примеры: {info.get('chip_buttons')}")
        if info.get("examples_title_visible"):
            problems.append(f"виден заголовок примеров: {info.get('examples_title_visible')}")

        # «?» у label поля задачи — на одной строке с текстом label.
        geo = page.evaluate(
            """() => {
              const label = document.querySelector('#request-text-label')
                || document.querySelector('#section-new label[for="request-text"]');
              if (!label) return { error: 'нет label поля задачи' };
              const scope = label.closest('.field') || label.parentElement || label;
              const tip = scope.querySelector('.help-tip');
              if (!tip) return { error: 'нет .help-tip у label поля задачи' };
              const lr = label.getBoundingClientRect();
              const tr = tip.getBoundingClientRect();
              const overlap = Math.min(lr.bottom, tr.bottom) > Math.max(lr.top, tr.top);
              return {
                label: { x: lr.x, y: lr.y, top: lr.top, bottom: lr.bottom, h: lr.height },
                tip: { x: tr.x, y: tr.y, top: tr.top, bottom: tr.bottom, h: tr.height },
                overlap,
                dy: Math.abs((tr.top + tr.height / 2) - (lr.top + lr.height / 2)),
                tipVisible: tr.width > 0 && tr.height > 0,
              };
            }"""
        )
        if geo.get("error"):
            problems.append(str(geo.get("error")))
        else:
            dy = float(geo.get("dy") or 999)
            overlap = bool(geo.get("overlap"))
            if not geo.get("tipVisible"):
                problems.append("кнопка «?» у label поля задачи не видна")
            if not (overlap or dy < 16):
                problems.append(
                    f"«?» не на одной строке с label поля задачи: overlap={overlap}, dy={dy:.1f}, "
                    f"label={geo.get('label')}, tip={geo.get('tip')}"
                )

        # Hint под селектором модели короче 130 символов.
        hint_len = page.evaluate(
            """() => {
              const hint = document.querySelector('#prompt-gen-model-hint');
              if (!hint) return -1;
              return (hint.innerText || '').trim().length;
            }"""
        )
        if hint_len < 0:
            problems.append("нет #prompt-gen-model-hint под селектором модели")
        elif int(hint_len) >= 130:
            problems.append(f"hint под селектором модели слишком длинный: {hint_len} символов (нужно < 130)")

        shot(page, screenshots_dir, "nextgen-new-clean-1280-dark.png")
        finish(
            sid, name, problems,
            f"запрещённых текстов/чипсов нет; «?» на строке label (dy={float(geo.get('dy') or 0):.1f}); "
            f"hint={hint_len} символов",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 2: AI-PRO-DEFAULT-2PASS
# ---------------------------------------------------------------------------

def scenario_pro_default_2pass(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "AI-PRO-DEFAULT-2PASS"
    name = "Профессиональный режим по умолчанию: 2 прохода (черновик → самокритика), 2 вызова"
    problems: list[str] = []
    context, page = make_context(browser, sid, color_scheme="dark")
    try:
        goto_app(page, app_url)
        set_theme(page, "dark")
        ready, reason = new_ui_ready(page)
        if not ready:
            finish(sid, name, [reason], "")
            return
        quality = selected_quality(page)
        if quality != "pro":
            problems.append(f"по умолчанию выбран quality={quality!r}, ожидался «pro»")

        gen = generate_prompt(
            page, mock_url,
            task=TASK_TELEGRAM, model=MODEL_PRICED, quality="pro",
            expect_marker=MOCK_CRITIQUE_FINAL,
        )
        problems.extend(gen["problems"])
        stats = gen["stats"]
        text = str(gen.get("text") or "")
        passes_text = ""
        if gen["status"] == "done":
            if MOCK_DRAFT_SEED in text:
                problems.append("на экране первый черновик (MOCK_DRAFT_SEED) — должен быть финал 2-го прохода")
            if MOCK_THINKING_MARKER in text:
                problems.append("thinking-маркер модели утёк в текст промпта")
            if UNIQUE_TOKEN not in text:
                problems.append(f"в финальном промпте нет «{UNIQUE_TOKEN}»")
            if visible_text_present(page, "Вопрос 1 из", ["#task-state", "#prompt-result-slot", "#new-prompt-card"]):
                problems.append("показаны уточняющие вопросы анкеты («Вопрос 1 из …»)")
            if visible_text_present(page, "Обязательный", ["#task-state", ".questions", ".question-card"]):
                problems.append("показан бейдж «Обязательный» — анкета в потоке")
            passes_text = ""
            try:
                passes_loc = page.locator('[data-testid="passes-note"]').first
                if passes_loc.count():
                    passes_text = passes_loc.inner_text().strip()
                else:
                    problems.append("нет [data-testid=\"passes-note\"] с числом проходов")
            except Exception:
                problems.append("не удалось прочитать passes-note")
            if passes_text and "2" not in passes_text:
                problems.append(f"passes-note не показывает 2 прохода: «{passes_text[:120]}»")
            badge = ""
            try:
                b = page.locator('[data-testid="prompt-result"] .version-source-badge').first
                if b.count():
                    badge = b.inner_text().strip()
            except Exception:
                badge = ""
            if not badge:
                problems.append("в карточке результата нет бейджа источника версии")
            elif not re.search(r"модел|MODEL|" + re.escape(MODEL_PRICED), badge, re.IGNORECASE) or "шаблон" in badge.lower():
                problems.append(f"источник версии не «модель»: «{badge[:120]}»")

        # Ровно 2 новых chat-вызова с момента сброса.
        calls = int(stats.get("chat_calls") or 0)
        log = stats.get("calls_log") or []
        if calls != 2:
            problems.append(f"ожидалось ровно 2 chat-вызова (2 прохода), получено {calls}")
        if len(log) != 2:
            problems.append(f"calls_log должен содержать 2 вызова, в нём {len(log)}")
        else:
            first_text = call_messages_text(log[0])
            second_text = call_messages_text(log[1])
            if MOCK_DRAFT_SEED in first_text:
                problems.append("первый вызов уже содержит MOCK_DRAFT_SEED (должен быть запросом без черновика)")
            if MOCK_DRAFT_SEED not in second_text:
                problems.append("во втором вызове messages нет черновика первого прохода (MOCK_DRAFT_SEED)")
            for index, entry in enumerate(log):
                model = str((entry or {}).get("model") or "")
                if model != MODEL_PRICED:
                    problems.append(f"вызов #{index + 1} ушёл не в {MODEL_PRICED}: model={model!r}")

        body = _latest_prompt_body(gen.get("new_requests") or [])
        if body.get("quality") != "pro":
            problems.append(f"в теле запроса quality={body.get('quality')!r}, ожидалось «pro»")
        if body.get("improve") is True:
            problems.append("обычная генерация помечена как improve=true")

        shot(page, screenshots_dir, "nextgen-pro-result-1280-dark.png")
        finish(
            sid, name, problems,
            f"2 прохода: 2 вызова; во 2-м есть черновик; на экране {MOCK_CRITIQUE_FINAL}; source=model; "
            f"passes-note: «{passes_text[:60]}»",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 3: AI-FAST-1PASS
# ---------------------------------------------------------------------------

def scenario_fast_1pass(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "AI-FAST-1PASS"
    name = "«Быстро»: 1 проход, 1 вызов модели; попутно путь неизвестной цены (zai → инлайн-цена)"
    problems: list[str] = []
    context, page = make_context(browser, sid, color_scheme="dark")
    try:
        goto_app(page, app_url)
        set_theme(page, "dark")
        ready, reason = new_ui_ready(page)
        if not ready:
            finish(sid, name, [reason], "")
            return
        if not select_quality(page, "fast"):
            problems.append("не удалось переключить «Глубину создания промпта» на «Быстро»")
        gen = generate_prompt(
            page, mock_url,
            task=TASK_TELEGRAM, model=MODEL_ZAI, quality="fast",
            expect_marker=MOCK_DRAFT_SEED,
        )
        problems.extend(gen["problems"])
        stats = gen["stats"]
        text = str(gen.get("text") or "")
        if gen["status"] == "done":
            if MOCK_CRITIQUE_FINAL in text:
                problems.append("в быстром режиме показан финал 2-го прохода (MOCK_CRITIQUE_FINAL)")
            if MOCK_THINKING_MARKER in text:
                problems.append("thinking-маркер модели (chunked) утёк в текст промпта")
            passes_text = ""
            try:
                passes_loc = page.locator('[data-testid="passes-note"]').first
                if passes_loc.count():
                    passes_text = passes_loc.inner_text().strip()
                else:
                    problems.append("нет [data-testid=\"passes-note\"]")
            except Exception:
                passes_text = ""
            if passes_text and ("1" not in passes_text or "2" in passes_text):
                problems.append(f"passes-note не соответствует 1 проходу: «{passes_text[:120]}»")
            badge = ""
            try:
                b = page.locator('[data-testid="prompt-result"] .version-source-badge').first
                if b.count():
                    badge = b.inner_text().strip()
            except Exception:
                badge = ""
            if badge and ("шаблон" in badge.lower()):
                problems.append(f"источник версии — шаблон, а не модель: «{badge[:120]}»")

        calls = int(stats.get("chat_calls") or 0)
        log = stats.get("calls_log") or []
        if calls != 1:
            problems.append(f"ожидался ровно 1 chat-вызов, получено {calls}")
        if len(log) != 1:
            problems.append(f"calls_log должен содержать 1 вызов, в нём {len(log)}")
        else:
            entry = log[0] or {}
            if str(entry.get("model") or "") != MODEL_ZAI:
                # После инлайн-сохранения цены модель та же zai-glm-5-3-flash.
                problems.append(f"вызов ушёл не в {MODEL_ZAI}: model={entry.get('model')!r}")
            joined = call_messages_text(entry)
            if MOCK_DRAFT_SEED in joined:
                problems.append("в запросе быстрого режима уже есть MOCK_DRAFT_SEED (должен быть только черновик в ответе)")
            if TASK_TELEGRAM[:24] not in joined:
                problems.append("в сообщении к модели нет сырья задачи")

        body = _latest_prompt_body(gen.get("new_requests") or [])
        if body.get("quality") != "fast":
            problems.append(f"в теле запроса quality={body.get('quality')!r}, ожидалось «fast»")

        shot(page, screenshots_dir, "nextgen-fast-result-1280-dark.png")
        finish(
            sid, name, problems,
            f"1 вызов (fast), на экране {MOCK_DRAFT_SEED}; passes-note 1; zai без цены прошёл через инлайн-цену",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 4: AI-ACE-IMPROVE
# ---------------------------------------------------------------------------

def scenario_ace_improve(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "AI-ACE-IMPROVE"
    name = "ACE-«Улучшить»: 1 вызов, прежний промпт и improve_note в messages, новая версия"
    problems: list[str] = []
    context, page = make_context(browser, sid, color_scheme="dark")
    try:
        goto_app(page, app_url)
        set_theme(page, "dark")
        ready, reason = new_ui_ready(page)
        if not ready:
            finish(sid, name, [reason], "")
            return
        gen = generate_prompt(
            page, mock_url,
            task=TASK_TELEGRAM, model=MODEL_PRICED, quality="pro",
            expect_marker=MOCK_CRITIQUE_FINAL,
        )
        problems.extend(gen["problems"])
        if gen["status"] != "done":
            finish(sid, name, problems, "")
            return
        versions_before = _wait_new_versions(page, 1, 6000)
        n_before = len(versions_before)
        if n_before < 1:
            problems.append("после генерации список версий на экране пуст")

        # Поле пожелания улучшения + кнопка «Улучшить».
        note_loc = wait_any(page, SEL["improve_note"], timeout_ms=8000, visible=True)
        if note_loc is None:
            problems.append("нет видимого поля [data-testid=\"improve-note\"]")
        else:
            note_loc.fill(IMPROVE_NOTE)
            page.wait_for_timeout(150)
        improve_btn = locator_first(page, SEL["improve_btn"], visible=True)
        if improve_btn is None:
            improve_btn = locator_first(page, [
                '[data-testid="prompt-result"] button:has-text("Улучшить")',
                'button:has-text("Улучшить")',
            ], visible=True)
        if improve_btn is None:
            problems.append("нет кнопки «Улучшить»")
            finish(sid, name, problems, "")
            return

        mock_reset(mock_url)
        requests_before = len(PROMPT_REQUESTS)
        improve_btn.click()
        status, text = drive_generation(page, expect_marker=MOCK_ACE_IMPROVED, timeout_ms=50000)
        if status != "done":
            problems.append(
                f"результат с {MOCK_ACE_IMPROVED} не появился (status={status}): "
                f"{text[:200] or body_snippet(page)}"
            )
        else:
            if UNIQUE_TOKEN not in text:
                problems.append(f"в улучшенном промпте потерян токен «{UNIQUE_TOKEN}»")
            if "лимит 500 строк" not in text:
                problems.append("в улучшенном промпте нет эха пожелания «лимит 500 строк»")
            if MOCK_THINKING_MARKER in text:
                problems.append("thinking-маркер утёк в улучшенный промпт")

        stats = mock_stats(mock_url)
        calls = int(stats.get("chat_calls") or 0)
        log = stats.get("calls_log") or []
        if calls != 1:
            problems.append(f"«Улучшить» должен сделать ровно 1 chat-вызов, получено {calls}")
        if len(log) != 1:
            problems.append(f"calls_log должен содержать 1 вызов, в нём {len(log)}")
        else:
            joined = call_messages_text(log[0])
            if UNIQUE_TOKEN not in joined:
                problems.append(f"в messages улучшения нет прежнего промпта (токен {UNIQUE_TOKEN})")
            if MOCK_CRITIQUE_FINAL not in joined:
                problems.append("в messages улучшения нет текущего промпта (MOCK_CRITIQUE_FINAL)")
            if "лимит 500 строк" not in joined:
                problems.append("в messages улучшения нет фразы improve_note «лимит 500 строк»")
            if str((log[0] or {}).get("model") or "") != MODEL_PRICED:
                problems.append(f"улучшение ушло не в {MODEL_PRICED}")

        body = _latest_prompt_body(PROMPT_REQUESTS[requests_before:])
        if body.get("improve") is not True:
            problems.append("в теле запроса улучшения нет improve=true")
        if "лимит 500 строк" not in str(body.get("improve_note") or ""):
            problems.append(f"improve_note не передан в запросе: {body.get('improve_note')!r}")
        if UNIQUE_TOKEN not in str(body.get("base_prompt_text") or ""):
            problems.append("base_prompt_text в запросе улучшения не содержит прежний промпт (chat_id)")

        versions_after = _wait_new_versions(page, n_before + 1, 8000)
        if len(versions_after) != n_before + 1:
            problems.append(f"версий на экране должно стать {n_before + 1}, сейчас {len(versions_after)}")
        card_text = ""
        try:
            card_text = page.locator("#versions-card").first.inner_text()
        except Exception:
            card_text = ""
        if "Версия №1" not in card_text:
            problems.append("в #versions-card не осталась старая версия №1")
        if "Версия №2" not in card_text:
            problems.append("в #versions-card нет новой версии №2")

        set_theme(page, "dark")
        page.wait_for_timeout(200)
        shot(page, screenshots_dir, "nextgen-ace-improved-1280-dark.png")
        finish(
            sid, name, problems,
            f"1 вызов; chat_id и improve_note в messages; MOCK_ACE_IMPROVED на экране; "
            f"версий {n_before}→{len(versions_after)}; старая версия сохранена",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 5: VERSIONS-MOVED-NO-ERROR
# ---------------------------------------------------------------------------

def scenario_versions_moved_no_error(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "VERSIONS-MOVED-NO-ERROR"
    name = "#versions-card перенесена в #section-new, список версий рендерится, details закрыт, 0 pageerror"
    problems: list[str] = []
    context, page = make_context(browser, sid, color_scheme="dark")
    try:
        goto_app(page, app_url)
        set_theme(page, "dark")
        ready, reason = new_ui_ready(page)
        if not ready:
            finish(sid, name, [reason], "")
            return
        gen = generate_prompt(
            page, mock_url,
            task=TASK_TELEGRAM, model=MODEL_PRICED, quality="fast",
            expect_marker=MOCK_DRAFT_SEED,
        )
        problems.extend(gen["problems"])
        if gen["status"] != "done":
            finish(sid, name, problems, "")
            return
        page.wait_for_timeout(600)

        info = page.evaluate(
            """() => {
              const card = document.querySelector('#versions-card');
              const secNew = document.querySelector('#section-new');
              const secPrompt = document.querySelector('#section-prompt');
              const inNew = !!(card && secNew && secNew.contains(card));
              const inPrompt = !!(card && secPrompt && secPrompt.contains(card));
              const list = card ? card.querySelector('#versions-list') : null;
              const rows = list ? list.querySelectorAll('[data-testid="version-row"]').length : 0;
              const radios = list ? list.querySelectorAll('input[type="radio"]').length : 0;
              const status = document.querySelector('#versions-status');
              const statusText = status ? (status.innerText || '') : '';
              const adv = card ? card.querySelector('details.versions-advanced') : null;
              const advExists = !!adv;
              const advOpen = adv ? adv.open : null;
              return {
                cardExists: !!card, inNew, inPrompt, rows, radios, statusText,
                advExists, advOpen,
                editorVisible: null, compareA: null, compareB: null,
              };
            }"""
        )
        # Видимость внутри закрытых <details> проверяем через Playwright
        # (getBoundingClientRect в Chrome возвращает бокс и у скрытого контента).
        editor_shown = is_visible(page, "#version-editor")
        compare_a_shown = is_visible(page, "#compare-a")
        compare_b_shown = is_visible(page, "#compare-b")
        if not info.get("cardExists"):
            problems.append("#versions-card не найдена")
        if not info.get("inNew"):
            problems.append("#versions-card не внутри #section-new")
        if info.get("inPrompt"):
            problems.append("#versions-card всё ещё внутри #section-prompt")
        if int(info.get("rows") or 0) <= 0 and int(info.get("radios") or 0) <= 0:
            problems.append("в #versions-card список версий пуст (нет version-row/радиокнопок)")
        status_text = str(info.get("statusText") or "")
        if "safeDomId" in status_text:
            problems.append(f"в #versions-status утечка имени ошибки safeDomId: «{status_text[:160]}»")
        if "Версии недоступны" in status_text:
            problems.append(f"#versions-status показывает «Версии недоступны»: «{status_text[:160]}»")

        if not info.get("advExists"):
            problems.append("нет details.versions-advanced внутри #versions-card")
        else:
            if info.get("advOpen") is not False:
                problems.append(f"details.versions-advanced открыт по умолчанию (open={info.get('advOpen')})")
            if editor_shown or compare_a_shown or compare_b_shown:
                problems.append("редактор/сравнение видны до раскрытия details.versions-advanced")
            # Раскрыть details. Клик по summary.
            try:
                summary = page.locator('#versions-card details.versions-advanced summary').first
                summary.click()
                page.wait_for_timeout(350)
                open_now = bool(page.evaluate(
                    "() => { const adv = document.querySelector('#versions-card details.versions-advanced'); return !!(adv && adv.open); }"
                ))
                if not open_now:
                    problems.append("клик по summary не раскрыл details.versions-advanced")
                if not is_visible(page, "#version-editor"):
                    problems.append("#version-editor не виден после раскрытия details.versions-advanced")
                if not (is_visible(page, "#compare-a") and is_visible(page, "#compare-b")):
                    problems.append("#compare-a/#compare-b не видны после раскрытия details.versions-advanced")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"раскрытие details.versions-advanced: {type(exc).__name__}: {exc}")

        errs = scenario_pageerrors(sid)
        if errs:
            problems.append(
                "pageerror: " + "; ".join(f"{e['message'][:160]}" for e in errs[:3])
            )
        shot(page, screenshots_dir, "nextgen-versions-1280-dark.png")
        finish(
            sid, name, problems,
            f"#versions-card в #section-new; версий-строк {info.get('rows')} / радио {info.get('radios')}; "
            f"status без safeDomId; details открыт после клика; pageerror 0",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 6: EXPERIMENTS-SIMPLIFIED
# ---------------------------------------------------------------------------

def scenario_experiments_simplified(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "EXPERIMENTS-SIMPLIFIED"
    name = "«Проверка промпта» последняя в навигации, модели/бюджет в details, confirm снаружи, режимы QUICK/PRO/DEEP"
    problems: list[str] = []
    context, page = make_context(browser, sid, color_scheme="light")
    try:
        goto_app(page, app_url)
        set_theme(page, "light")
        page.wait_for_timeout(200)
        if not tab_nav(page, "prompt"):
            finish(sid, name, ["не удалось открыть вкладку #section-prompt"], "")
            return
        page.wait_for_timeout(600)

        nav = page.evaluate(
            """() => Array.from(document.querySelectorAll('[data-nav-link]')).map(a => ({
              name: a.getAttribute('data-nav-link'),
              href: a.getAttribute('href'),
              text: (a.innerText || '').trim(),
            }))"""
        )
        names = [str(item.get("name")) for item in nav]
        if "prompt" not in names or "chains" not in names:
            problems.append(f"в навигации нет prompt/chains: {names}")
        else:
            ip = names.index("prompt")
            ic = names.index("chains")
            if not (ip > ic):
                problems.append(f"вкладка #section-prompt не после «Цепочек»: порядок {names}")
            if ip != len(names) - 1:
                problems.append(f"вкладка #section-prompt не последняя: порядок {names}")
            prompt_text = str(nav[ip].get("text") or "")
            if "Проверка промпта" not in prompt_text:
                problems.append(f"текст кнопки навигации: «{prompt_text}», ожидалось «Проверка промпта»")

        h2 = page.locator("h2#title-prompt").first
        h2_text = h2.inner_text().strip() if h2.count() else ""
        if "Проверка промпта" not in h2_text:
            problems.append(f"h2#title-prompt: «{h2_text}», ожидалось «Проверка промпта …»")

        # details вокруг #launch-roles и #budget-preview — закрыт по умолчанию.
        details_info = page.evaluate(
            """() => {
              const roles = document.querySelector('#launch-roles');
              const budget = document.querySelector('#budget-preview');
              const det = (roles && roles.closest('details')) || (budget && budget.closest('details'));
              return {
                rolesExists: !!roles, budgetExists: !!budget,
                detExists: !!det, detOpen: det ? det.open : null,
                detTag: det ? det.tagName : '',
                sameDetails: !!(roles && budget && roles.closest('details') === budget.closest('details')),
                summaryText: det && det.querySelector('summary') ? (det.querySelector('summary').innerText || '').trim() : '',
              };
            }"""
        )
        if not (details_info.get("rolesExists") and details_info.get("budgetExists")):
            problems.append("#launch-roles или #budget-preview не найдены")
        if not details_info.get("detExists"):
            problems.append("#launch-roles/#budget-preview не внутри <details>")
        else:
            if str(details_info.get("detTag") or "").upper() != "DETAILS":
                problems.append("контейнер #launch-roles/#budget-preview не <details>")
            if details_info.get("detOpen") is not False:
                problems.append("details с #launch-roles/#budget-preview открыт по умолчанию")
            # Видимость элементов внутри закрытых <details> — через Playwright.
            if is_visible(page, "#launch-roles") or is_visible(page, "#budget-preview"):
                problems.append("#launch-roles/#budget-preview видны до раскрытия details")
            if not details_info.get("sameDetails"):
                problems.append("#launch-roles и #budget-preview в разных details")
            # Раскрыть details и убедиться, что блоки видны.
            try:
                summary = page.locator("#section-prompt details:has(#launch-roles) > summary, #section-prompt details:has(#budget-preview) > summary").first
                if not summary.count():
                    summary = page.locator("#section-prompt details > summary").first
                summary.click()
                page.wait_for_timeout(350)
                open_now = bool(page.evaluate(
                    "() => { const roles = document.querySelector('#launch-roles'); const det = roles && roles.closest('details'); return !!(det && det.open); }"
                ))
                if not open_now:
                    problems.append("клик по summary не раскрыл details «Модели и бюджет»")
                if not is_visible(page, "#launch-roles"):
                    problems.append("#launch-roles не видны после раскрытия details")
                # #budget-preview — пустая live-область до запроса оценки;
                # проверяем, что она не скрыта CSS/details, затем нажимаем
                # «Показать оценку бюджета» и ждём непустое содержимое.
                budget_unhidden = bool(page.evaluate(
                    """() => {
                      const el = document.querySelector('#budget-preview');
                      if (!el) return false;
                      if (el.hidden) return false;
                      if (el.closest('details:not([open])')) return false;
                      const cs = getComputedStyle(el);
                      return cs.display !== 'none' && cs.visibility !== 'hidden';
                    }"""
                ))
                if not budget_unhidden:
                    problems.append("#budget-preview скрыт (details/display) после раскрытия")
                else:
                    preview_btn = page.locator("#btn-preview").first
                    if preview_btn.count() and preview_btn.is_visible():
                        preview_btn.click()
                        deadline_pv = time.time() + 4.0
                        while time.time() < deadline_pv and not is_visible(page, "#budget-preview"):
                            page.wait_for_timeout(150)
                    if not is_visible(page, "#budget-preview"):
                        problems.append("#budget-preview не виден после раскрытия details и клика «Показать оценку бюджета»")
                # Вернуть details в свёрнутое состояние (как по умолчанию) для скриншота.
                try:
                    summary.click()
                    page.wait_for_timeout(200)
                except Exception:
                    pass
            except Exception as exc:  # noqa: BLE001
                problems.append(f"раскрытие details экспериментов: {type(exc).__name__}: {exc}")

        # Режимы: новые русские заголовки, data-mode/id/values QUICK/PRO/DEEP.
        modes = page.evaluate(
            """() => {
              const cards = Array.from(document.querySelectorAll('#modes-list .mode-card'));
              return cards.map(card => {
                const radio = card.querySelector('input[type="radio"]');
                const strong = card.querySelector('strong');
                return {
                  mode: card.getAttribute('data-mode'),
                  radioValue: radio ? radio.value : '',
                  radioId: radio ? radio.id : '',
                  title: strong ? (strong.innerText || '').trim() : '',
                  text: (card.innerText || '').trim(),
                };
              });
            }"""
        )
        mode_ids = [str(m.get("mode")) for m in modes]
        if mode_ids != ["QUICK", "PRO", "DEEP"]:
            problems.append(f"data-mode режимов: {mode_ids}, ожидалось QUICK/PRO/DEEP")
        radio_vals = [str(m.get("radioValue")) for m in modes]
        if radio_vals != ["QUICK", "PRO", "DEEP"]:
            problems.append(f"values радиокнопок режимов: {radio_vals}, ожидалось QUICK/PRO/DEEP")
        for mode in modes:
            text = str(mode.get("text") or "")
            if "QUICK — быстрый" in text or "QUICK —" in text:
                problems.append(f"старый заголовок режима в карточке: «{text[:100]}»")
            if not mode.get("title"):
                problems.append(f"у режима {mode.get('mode')} нет человеческого заголовка")
        if len(modes) != 3:
            problems.append(f"карточек режимов {len(modes)}, ожидалось 3")

        # Клик по QUICK не падает.
        reqs_before_click = len(PROMPT_REQUESTS)
        if modes:
            try:
                radio_quick = page.locator('#modes-list input[type="radio"][value="QUICK"]').first
                if radio_quick.count():
                    radio_quick.check(force=True)
                    page.wait_for_timeout(400)
                    checked = page.evaluate(
                        "() => { const r = document.querySelector('#modes-list input[type=\"radio\"][value=\"QUICK\"]'); return !!(r && r.checked); }"
                    )
                    if not checked:
                        radio_quick.evaluate(
                            "(el) => { el.click(); el.dispatchEvent(new Event('change', {bubbles: true})); }"
                        )
                        page.wait_for_timeout(300)
                        checked = page.evaluate(
                            "() => { const r = document.querySelector('#modes-list input[type=\"radio\"][value=\"QUICK\"]'); return !!(r && r.checked); }"
                        )
                    if not checked:
                        problems.append("клик по режиму QUICK не отметил радиокнопку")
                else:
                    problems.append("не найдена радиокнопка режима QUICK")
            except Exception as exc:  # noqa: BLE001
                problems.append(f"клик по режиму QUICK: {type(exc).__name__}: {exc}")

        # Чекбокс подтверждения запуска — СНАРУЖИ details и не скрыт в «Модели и бюджет».
        confirm_info = page.evaluate(
            """() => {
              const row = document.querySelector('#confirm-row');
              const chk = document.querySelector('#confirm-paid');
              const btn = document.querySelector('#btn-launch');
              return {
                rowExists: !!row, chkExists: !!chk,
                rowInDetails: !!(row && row.closest('details')),
                chkInDetails: !!(chk && chk.closest('details')),
                btnExists: !!btn,
                btnInDetails: !!(btn && btn.closest('details')),
                chkDisabled: chk ? !!chk.disabled : null,
              };
            }"""
        )
        if not (confirm_info.get("rowExists") and confirm_info.get("chkExists")):
            problems.append("нет #confirm-row / #confirm-paid")
        if confirm_info.get("rowInDetails") or confirm_info.get("chkInDetails"):
            problems.append("чекбокс подтверждения запуска (#confirm-paid/#confirm-row) спрятан внутри <details>")
        if not confirm_info.get("btnExists"):
            problems.append("нет кнопки #btn-launch")
        if confirm_info.get("btnInDetails"):
            problems.append("#btn-launch спрятана внутри <details>")

        errs = scenario_pageerrors(sid)
        if errs:
            problems.append("pageerror: " + "; ".join(e["message"][:160] for e in errs[:3]))

        set_theme(page, "light")
        page.wait_for_timeout(250)
        shot(page, screenshots_dir, "nextgen-experiments-1280-light.png")
        finish(
            sid, name, problems,
            f"навигация: {names}; h2 «{h2_text}»; details закрыт, после клика #launch-roles/#budget-preview видны; "
            f"режимы {mode_ids}; confirm снаружи details",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 7: CHAINS-CHAT-WORKSPACE-FROM-PROMPT
# ---------------------------------------------------------------------------

def _chain_target_fill_title(page, title: str) -> bool:
    for selector in (
        '[data-testid="chain-target-title"]',
        "#chain-target-title",
        '[data-testid="chain-target-panel"] input[type="text"]',
    ):
        loc = page.locator(selector).first
        try:
            if loc.count() and loc.is_visible():
                loc.fill(title)
                page.wait_for_timeout(120)
                return True
        except Exception:
            continue
    return False


def _chain_target_select_existing(page, chain_id: str, title: str) -> bool:
    radio = page.locator('input[name="chain-target-kind"][value="existing"]').first
    try:
        if radio.count():
            radio.check(force=True)
            page.wait_for_timeout(200)
    except Exception:
        try:
            radio.evaluate("(el) => { el.click(); el.dispatchEvent(new Event('change', {bubbles:true})); }")
            page.wait_for_timeout(200)
        except Exception:
            pass
    for selector in (
        '[data-testid="chain-target-existing-select"]',
        "#chain-target-existing-select",
        '[data-testid="chain-target-panel"] select',
    ):
        loc = page.locator(selector).first
        try:
            if loc.count() and loc.is_visible():
                try:
                    loc.select_option(value=chain_id)
                except Exception:
                    loc.select_option(label=title)
                page.wait_for_timeout(200)
                return True
        except Exception:
            continue
    return False


def _chain_target_confirm(page) -> bool:
    btn = locator_first(page, SEL["chain_target_confirm"], visible=True)
    if btn is None:
        return False
    btn.click()
    return True


def scenario_chains_open_from_prompt(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "CHAINS-CHAT-WORKSPACE-FROM-PROMPT"
    name = "Промпт → «Продолжить в цепочке» → новая цепочка-чат → шаг 2 → запуск → результаты mock"
    problems: list[str] = []
    context, page = make_context(browser, sid, color_scheme="dark")
    try:
        goto_app(page, app_url)
        set_theme(page, "dark")
        ready, reason = new_ui_ready(page)
        if not ready:
            finish(sid, name, [reason], "")
            return
        gen = generate_prompt(
            page, mock_url,
            task=TASK_TELEGRAM, model=MODEL_PRICED, quality="pro",
            expect_marker=MOCK_CRITIQUE_FINAL,
        )
        problems.extend(gen["problems"])
        if gen["status"] != "done":
            finish(sid, name, problems, "")
            return

        send_btn = wait_any(page, SEL["send_to_chain"], timeout_ms=8000, visible=True)
        if send_btn is None:
            problems.append("нет кнопки [data-testid=\"send-to-chain\"] после генерации")
            finish(sid, name, problems, "")
            return
        send_btn.click()
        panel = wait_any(page, SEL["chain_target_panel"], timeout_ms=8000, visible=True)
        if panel is None:
            problems.append("панель [data-testid=\"chain-target-panel\"] не появилась")
            finish(sid, name, problems, "")
            return
        # Вариант «Новая цепочка» (radio value=new / id chain-target-new).
        try:
            new_radio = page.locator('input[name="chain-target-kind"][value="new"], #chain-target-new').first
            if new_radio.count():
                try:
                    if not new_radio.is_checked():
                        new_radio.check(force=True)
                except Exception:
                    new_radio.evaluate("(el) => { el.click(); el.dispatchEvent(new Event('change', {bubbles:true})); }")
                page.wait_for_timeout(200)
        except Exception:
            pass
        if not _chain_target_fill_title(page, CHAIN_TITLE):
            problems.append("не заполнилось поле названия новой цепочки в chain-target-panel")
        if not _chain_target_confirm(page):
            problems.append("не нажалась кнопка [data-testid=\"chain-target-confirm\"]")
            finish(sid, name, problems, "")
            return

        # Ждём: активна вкладка «Цепочки», редактор открыт, цепочка в списке.
        deadline = time.time() + 12.0
        opened = False
        while time.time() < deadline:
            st_sec = page.evaluate(
                """() => {
                  const sec = document.querySelector('#section-chains');
                  const nav = document.querySelector('[data-nav-link="chains"]');
                  const ed = document.querySelector('#chain-editor-card');
                  const vis = (el) => {
                    if (!el) return false;
                    if (el.hidden) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                  };
                  return {
                    secVisible: !!sec && !sec.hidden && vis(sec),
                    navCurrent: !!(nav && nav.getAttribute('aria-current') === 'page'),
                    editorVisible: vis(ed),
                  };
                }"""
            )
            if st_sec.get("secVisible") and st_sec.get("editorVisible"):
                opened = True
                break
            page.wait_for_timeout(220)
        if not opened:
            problems.append("после подтверждения вкладка «Цепочки»/редактор цепочки не открылись")
        if not page.locator('[data-nav-link="chains"][aria-current="page"]').count():
            problems.append("вкладка «Цепочки» не стала активной в навигации")

        # Цепочка в левом списке (список грузится асинхронно после openChainEditor).
        list_text = ""
        deadline = time.time() + 8.0
        while time.time() < deadline:
            try:
                list_text = page.locator("#chains-list").first.inner_text()
            except Exception:
                list_text = ""
            if CHAIN_TITLE in list_text:
                break
            page.wait_for_timeout(220)
        if CHAIN_TITLE not in list_text:
            problems.append(f"слева в списке нет цепочки «{CHAIN_TITLE}»: «{list_text[:160]}»")
        list_items = page.locator("#chains-list .chain-list-item")
        if list_items.count() < 1:
            problems.append("в левом списке нет .chain-list-item")

        # Шаг 1 содержит текст промпта.
        steps = chain_step_texts(page)
        if len(steps) != 1:
            problems.append(f"после переноса промпта в цепочке {len(steps)} шагов, ожидался 1")
        elif UNIQUE_TOKEN not in steps[0] or (MOCK_CRITIQUE_FINAL not in steps[0] and MOCK_TAILORED_MARKER not in steps[0]):
            problems.append(f"шаг 1 не содержит текст нашего промпта: «{steps[0][:160]}»")

        # "+ Добавить следующий шаг" → шаг 2 с инструкцией.
        add_btn = page.locator("#btn-chain-add-step").first
        if not add_btn.count():
            problems.append("нет кнопки #btn-chain-add-step («+ Добавить следующий шаг»)")
            finish(sid, name, problems, "")
            return
        add_btn.click()
        page.wait_for_timeout(450)
        steps = chain_step_texts(page)
        if len(steps) != 2:
            problems.append(f"после «+ Добавить следующий шаг» шагов {len(steps)}, ожидалось 2")
        else:
            problems.extend(fill_chain_step(
                page, 1, prompt_text=STEP2_INSTRUCTION, title="Проверка дубликатов"
            ))

        # Сохранение перед стартом (явное, с ожиданием PUT).
        page.wait_for_timeout(300)
        saved_ok, saved_note = save_chain(page)
        if not saved_ok:
            problems.append(f"сохранение цепочки не удалось: {saved_note}")
            finish(sid, name, problems, "")
            return
        # Серверная проверка: 2 шага и текст инструкции шага 2.
        st_chains, chains_data = browser_fetch(page, "/api/chains")
        chains = (chains_data or {}).get("chains") if isinstance(chains_data, dict) else []
        chain_meta = next(
            (c for c in (chains or []) if isinstance(c, dict) and c.get("title") == CHAIN_TITLE), None
        )
        if not chain_meta:
            problems.append("цепочка с нашим названием не найдена в GET /api/chains")
            finish(sid, name, problems, "")
            return
        chain_id = str(chain_meta.get("chain_id"))
        st_full, full = browser_fetch(page, f"/api/chains/{chain_id}")
        full_steps = (full or {}).get("steps") if isinstance(full, dict) else []
        if st_full != 200 or not isinstance(full_steps, list) or len(full_steps) != 2:
            problems.append(f"в сохранённой цепочке {len(full_steps) if isinstance(full_steps, list) else '?'} шагов (ожидалось 2)")
        elif STEP2_INSTRUCTION not in str(full_steps[1].get("prompt_text") or ""):
            problems.append("инструкция шага 2 не сохранилась на сервере")

        # Запуск процесса с подтверждением плана.
        model_choice = ensure_chain_task_model(page)
        if not model_choice.get("ok"):
            problems.append(f"не удалось выбрать модель для шагов цепочки: {model_choice}")
        mock_reset(mock_url)
        run_info = start_chain_run(page, action_selector="#btn-chain-run-start", timeout_s=75)
        if run_info["problems"]:
            problems.extend(run_info["problems"])
        run = run_info.get("run") or {}
        run_steps = chain_steps_of(run)
        if run.get("status") != "completed":
            problems.append(
                f"статус запуска цепочки {run.get('status')!r}, ожидался completed; error={str(run.get('error') or '')[:160]}"
            )
        if len(run_steps) != 2:
            problems.append(f"в результате запуска {len(run_steps)} шагов, ожидалось 2")
        else:
            for index, step in enumerate(run_steps):
                if step.get("state") != "done":
                    problems.append(f"шаг {index + 1} состояние {step.get('state')!r}, ожидалось done")
                if not str(step.get("result_text") or "").strip():
                    problems.append(f"результат шага {index + 1} пуст")
                elif MOCK_GENERIC_ANSWER not in str(step.get("result_text") or ""):
                    problems.append(
                        f"результат шага {index + 1} не от mock: «{str(step.get('result_text'))[:120]}»"
                    )
        if int(run.get("chain", {}).get("calls_used", -1)) != 2:
            problems.append(f"calls_used={run.get('chain', {}).get('calls_used')!r}, ожидалось 2")

        stats = mock_stats(mock_url)
        if int(stats.get("chat_calls") or 0) != 2:
            problems.append(f"mock получил {stats.get('chat_calls')} вызовов за запуск 2 шагов, ожидалось 2")
        log = stats.get("calls_log") or []
        if len(log) == 2:
            if STEP2_INSTRUCTION not in call_messages_text(log[1]):
                problems.append("второй шаг не отправил инструкцию шага 2 в модель")
            if UNIQUE_TOKEN not in call_messages_text(log[0]):
                problems.append("первый шаг не отправил текст промпта (chat_id) в модель")

        # UI: статус «Завершён» и видимые результаты шагов mock.
        # Опрос страницы идёт своим таймером (~400мс), поэтому даём UI
        # до 6 секунд догнать уже завершённый на сервере прогон.
        ui_deadline = time.time() + 6.0
        ui_text = ""
        while time.time() < ui_deadline:
            try:
                ui_text = page.locator("#chain-run-progress").first.text_content() or ""
            except Exception:
                ui_text = ""
            if "Завершён" in ui_text and page.locator('[data-testid="chain-result-card"]').count() >= 2:
                break
            page.wait_for_timeout(150)
        if "Завершён" not in ui_text:
            problems.append(f"в #chain-run-progress нет статуса «Завершён»: «{ui_text[:160]}»")
        if MOCK_GENERIC_ANSWER not in ui_text:
            problems.append("в результатах шагов на экране нет ответа mock")
        result_cards = page.locator('[data-testid="chain-result-card"]')
        result_texts = page.locator('[data-testid="chain-result-text"]')
        if result_cards.count() < 2:
            problems.append(f"карточек результатов шагов {result_cards.count()}, ожидалось 2")
        try:
            shown = [result_texts.nth(i).inner_text().strip() for i in range(result_texts.count())]
        except Exception:
            shown = []
        if len(shown) < 2 or not all(shown[:2]):
            problems.append("результаты шагов в UI пустые/не видны")

        set_theme(page, "dark")
        page.wait_for_timeout(250)
        shot(page, screenshots_dir, "nextgen-chain-feed-1280-dark.png")

        # Мобильная ширина 380: без горизонтального скролла.
        m_ctx, m_page = make_context(
            browser, sid + "-mobile", width=380, height=844,
            color_scheme="dark", touch=True, mobile=True,
        )
        try:
            goto_app(m_page, app_url)
            set_theme(m_page, "dark")
            tab_nav(m_page, "chains")
            m_page.wait_for_timeout(400)
            open_chain_in_list(m_page, chain_id, CHAIN_TITLE)
            m_page.wait_for_timeout(600)
            overflow = m_page.evaluate(
                "() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})"
            )
            if int(overflow["sw"]) > int(overflow["iw"]) + 1:
                problems.append(
                    f"380px цепочки: горизонтальный скролл ({overflow['sw']} > {overflow['iw']})"
                )
            shot(m_page, screenshots_dir, "nextgen-chain-mobile-380-dark.png")
        finally:
            try:
                m_ctx.close()
            except Exception:
                pass

        finish(
            sid, name, problems,
            f"цепочка «{CHAIN_TITLE}» создана из промпта; 2 шага; запуск completed; "
            f"2 вызова mock; результаты шагов непустые; 380px без скролла",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 8: CHAINS-PERSIST-AND-RESUME-ADD-EXISTING
# ---------------------------------------------------------------------------

def scenario_chains_persist_resume_add_existing(
    browser, app_url: str, mock_url: str, screenshots_dir: Path
) -> None:
    sid = "CHAINS-PERSIST-AND-RESUME-ADD-EXISTING"
    name = "Перезагрузка сохраняет цепочку; «Продолжить в цепочке» → в существующую (3 шага); resume после FAIL_ONCE_TEST"
    problems: list[str] = []
    context, page = make_context(browser, sid, color_scheme="dark")
    try:
        goto_app(page, app_url)
        set_theme(page, "dark")
        tab_nav(page, "chains")
        page.wait_for_timeout(500)

        st, data = browser_fetch(page, "/api/chains")
        chains = (data or {}).get("chains") if isinstance(data, dict) else []
        target = next(
            (c for c in (chains or []) if isinstance(c, dict) and c.get("title") == CHAIN_TITLE), None
        )
        if not target:
            finish(sid, name, [f"не найдена цепочка «{CHAIN_TITLE}» (нужен сценарий CHAINS-…-FROM-PROMPT)"], "")
            return
        chain_id = str(target.get("chain_id"))

        st_full, full = browser_fetch(page, f"/api/chains/{chain_id}")
        steps0 = (full or {}).get("steps") if isinstance(full, dict) else []
        if len(steps0 or []) != 2:
            problems.append(f"до перезагрузки в цепочке {len(steps0 or [])} шагов, ожидалось 2")

        # Перезагрузка страницы: цепочка и 2 шага сохранены на сервере.
        page.reload(wait_until="domcontentloaded")
        page.wait_for_timeout(700)
        tab_nav(page, "chains")
        page.wait_for_timeout(500)
        list_text = ""
        try:
            list_text = page.locator("#chains-list").first.inner_text()
        except Exception:
            list_text = ""
        if CHAIN_TITLE not in list_text:
            problems.append("после перезагрузки цепочка пропала из левого списка")
        if not open_chain_in_list(page, chain_id, CHAIN_TITLE):
            problems.append("после перезагрузки не удалось открыть цепочку из списка")
        page.wait_for_timeout(400)
        reopened_steps = chain_step_texts(page)
        if len(reopened_steps) != 2:
            problems.append(f"после перезагрузки в редакторе {len(reopened_steps)} шагов, ожидалось 2")
        st_after_reload, full_after = browser_fetch(page, f"/api/chains/{chain_id}")
        reload_steps = (full_after or {}).get("steps") if isinstance(full_after, dict) else []
        if st_after_reload != 200 or len(reload_steps or []) != 2:
            problems.append(
                f"GET /api/chains/{chain_id} после reload: status={st_after_reload}, шагов {len(reload_steps or [])}"
            )

        # Второй промпт → «Продолжить в цепочке» → в существующую.
        tab_nav(page, "new")
        page.wait_for_timeout(350)
        ready, reason = new_ui_ready(page)
        if not ready:
            problems.append(reason)
            finish(sid, name, problems, "")
            return
        gen2 = generate_prompt(
            page, mock_url,
            task=TASK_SECOND, model=MODEL_PRICED, quality="fast",
            expect_marker=MOCK_DRAFT_SEED,
        )
        problems.extend(gen2["problems"])
        if gen2["status"] != "done":
            finish(sid, name, problems, "")
            return

        send_btn = wait_any(page, SEL["send_to_chain"], timeout_ms=8000, visible=True)
        if send_btn is None:
            problems.append("нет кнопки send-to-chain у второго промпта")
            finish(sid, name, problems, "")
            return
        send_btn.click()
        panel = wait_any(page, SEL["chain_target_panel"], timeout_ms=8000, visible=True)
        if panel is None:
            problems.append("панель chain-target-panel не появилась для второго промпта")
            finish(sid, name, problems, "")
            return
        if not _chain_target_select_existing(page, chain_id, CHAIN_TITLE):
            problems.append("не удалось выбрать существующую цепочку в chain-target-panel")
            finish(sid, name, problems, "")
            return
        confirm_btn = locator_first(page, SEL["chain_target_confirm"], visible=True)
        if confirm_btn is None:
            problems.append("не нажалась кнопка подтверждения chain-target-confirm")
            finish(sid, name, problems, "")
            return
        confirm_btn.click()

        deadline = time.time() + 12.0
        added = False
        while time.time() < deadline:
            st_c, data_c = browser_fetch(page, f"/api/chains/{chain_id}")
            steps_c = (data_c or {}).get("steps") if isinstance(data_c, dict) else []
            if st_c == 200 and isinstance(steps_c, list) and len(steps_c) == 3:
                added = True
                break
            page.wait_for_timeout(250)
        if not added:
            problems.append("после «Продолжить в цепочке → в существующую» в цепочке не стало 3 шагов")

        # Активна вкладка «Цепочки», цепочка открыта, 3 шага.
        opened = False
        deadline = time.time() + 8.0
        while time.time() < deadline:
            vis = page.evaluate(
                """() => {
                  const sec = document.querySelector('#section-chains');
                  const ed = document.querySelector('#chain-editor-card');
                  const vis = (el) => {
                    if (!el || el.hidden) return false;
                    const r = el.getBoundingClientRect();
                    return r.width > 0 && r.height > 0;
                  };
                  return !!(sec && !sec.hidden && vis(ed));
                }"""
            )
            if vis:
                opened = True
                break
            page.wait_for_timeout(220)
        if not opened:
            problems.append("после добавления в существующую цепочка не открылась на вкладке «Цепочки»")
        page.wait_for_timeout(500)
        title_val = ""
        try:
            title_val = page.locator("#chain-title-input").first.input_value()
        except Exception:
            title_val = ""
        if title_val.strip() != CHAIN_TITLE:
            problems.append(f"название открытой цепочки: {title_val!r}")
        ui_steps3 = chain_step_texts(page)
        if len(ui_steps3) != 3:
            problems.append(f"в редакторе после добавления {len(ui_steps3)} шагов, ожидалось 3")
        if len(ui_steps3) >= 2:
            if UNIQUE_TOKEN not in ui_steps3[0]:
                problems.append("прежний шаг 1 потерян после добавления в существующую")
            if STEP2_INSTRUCTION not in ui_steps3[1]:
                problems.append("прежний шаг 2 (инструкция дубликатов) потерян после добавления")

        set_theme(page, "light")
        page.wait_for_timeout(250)
        shot(page, screenshots_dir, "nextgen-chain-added-3steps-1280-light.png")

        # --- Resume после намеренной ошибки на ПОСЛЕДНЕМ шаге -----------
        # Шаг 3 получает маркер FAIL_ONCE_TEST: первый запуск — шаг 3 failed,
        # шаги 1–2 done; продолжение (skip_done) повторяет только шаг 3.
        try:
            cards = chain_step_cards(page)
            card3 = cards.nth(2)
            ta = _step_prompt_input(card3)
            if ta is None:
                problems.append("не найдено поле инструкции шага 3 для маркера FAIL_ONCE_TEST")
                finish(sid, name, problems, "")
                return
            current = ta.input_value()
            if FAIL_ONCE_MARKER not in current:
                ta.fill(current.rstrip() + "\n" + FAIL_ONCE_MARKER)
                page.wait_for_timeout(200)
            # Курсор в другое поле, чтобы гарантированно сработал input-event.
            title3 = _step_title_input(card3)
            if title3 is not None:
                try:
                    title3.click()
                except Exception:
                    pass
                page.wait_for_timeout(120)
            save_ok, save_note = save_chain(page)
            if not save_ok:
                problems.append(f"сохранение цепочки с FAIL_ONCE_TEST не удалось: {save_note}")
                finish(sid, name, problems, "")
                return
            st_chk, full_chk = browser_fetch(page, f"/api/chains/{chain_id}")
            steps_chk = (full_chk or {}).get("steps") if isinstance(full_chk, dict) else []
            if not (isinstance(steps_chk, list) and len(steps_chk) == 3 and FAIL_ONCE_MARKER in str(steps_chk[2].get("prompt_text") or "")):
                problems.append("маркер FAIL_ONCE_TEST не сохранился в шаге 3 на сервере")
                finish(sid, name, problems, "")
                return
        except Exception as exc:  # noqa: BLE001
            problems.append(f"подготовка шага 3 к сбою: {type(exc).__name__}: {exc}")
            finish(sid, name, problems, "")
            return

        model_choice2 = ensure_chain_task_model(page)
        if not model_choice2.get("ok"):
            problems.append(f"не удалось выбрать модель для шагов цепочки (resume): {model_choice2}")
        mock_reset(mock_url)
        first = start_chain_run(page, action_selector="#btn-chain-run-start", timeout_s=75)
        if first["problems"]:
            problems.extend(first["problems"])
        run1 = first.get("run") or {}
        steps1 = chain_steps_of(run1)
        first_states = [str(s.get("state")) for s in steps1]
        stats1 = mock_stats(mock_url)
        calls_first = int(stats1.get("chat_calls") or 0)
        if run1.get("status") != "error":
            problems.append(
                f"первый запуск (FAIL_ONCE_TEST в шаге 3) статус {run1.get('status')!r}, ожидался error"
            )
        if first_states != ["done", "done", "failed"]:
            problems.append(f"состояния шагов после первого запуска: {first_states}, ожидалось done/done/failed")
        if calls_first != 3:
            problems.append(f"первый запуск сделал {calls_first} вызовов, ожидалось 3 (по одному на шаг)")
        log1 = stats1.get("calls_log") or []
        if log1 and FAIL_ONCE_MARKER not in call_messages_text(log1[-1]):
            problems.append("последний вызов первого запуска не содержит маркер FAIL_ONCE_TEST")

        # Кнопка «Продолжить с места остановки» должна быть видна после error.
        resume_btn = page.locator("#btn-chain-resume").first
        visible_ok = False
        deadline = time.time() + 10.0
        while time.time() < deadline:
            try:
                if resume_btn.count() and resume_btn.is_visible():
                    visible_ok = True
                    break
            except Exception:
                pass
            page.wait_for_timeout(250)
        if not visible_ok:
            problems.append("кнопка «Продолжить с места остановки» (#btn-chain-resume) не видна после ошибки")
            finish(sid, name, problems, "")
            return

        # Состояние шагов 1 и 2 до resume (для проверки сохранности результатов).
        results_before = [str(s.get("result_text") or "") for s in steps1]
        calls_before_resume = calls_first

        second = start_chain_run(page, action_selector="#btn-chain-resume", timeout_s=75)
        if second["problems"]:
            problems.extend(second["problems"])
        run2 = second.get("run") or {}
        steps2 = chain_steps_of(run2)
        final_states = [str(s.get("state")) for s in steps2]
        if run2.get("status") != "completed":
            problems.append(
                f"продолжение (resume) статус {run2.get('status')!r}, ожидался completed; error={str(run2.get('error') or '')[:160]}"
            )
        if final_states != ["done", "done", "done"]:
            problems.append(f"состояния шагов после resume: {final_states}, ожидалось done/done/done")
        stats2 = mock_stats(mock_url)
        new_calls = int(stats2.get("chat_calls") or 0) - calls_before_resume
        if new_calls != 1:
            problems.append(
                f"resume сделал {new_calls} новых вызовов модели, ожидался 1 "
                f"(выполненные шаги 1–2 не должны вызываться повторно; всего {stats2.get('chat_calls')})"
            )
        log2 = stats2.get("calls_log") or []
        if new_calls >= 1 and log2:
            last_call = call_messages_text(log2[-1])
            if FAIL_ONCE_MARKER not in last_call:
                problems.append("новый вызов resume не относится к шагу 3 (нет FAIL_ONCE_TEST)")
            if TASK_SECOND[:20] and STEP2_INSTRUCTION in last_call and FAIL_ONCE_MARKER in last_call:
                # Нормально: шаг 3 — второй промпт; отличаем по счётчику вызовов.
                pass
        if len(steps2) == 3:
            for index in (0, 1):
                before_text = results_before[index] if index < len(results_before) else ""
                after_text = str(steps2[index].get("result_text") or "")
                if before_text and after_text != before_text:
                    problems.append(f"результат шага {index + 1} изменился после resume")
            if not str(steps2[2].get("result_text") or "").strip():
                problems.append("результат шага 3 пуст после успешного resume")
            elif MOCK_GENERIC_ANSWER not in str(steps2[2].get("result_text") or ""):
                problems.append("результат шага 3 не от mock после resume")

        errs = scenario_pageerrors(sid)
        if errs:
            problems.append("pageerror: " + "; ".join(e["message"][:160] for e in errs[:3]))

        finish(
            sid, name, problems,
            f"reload: 2 шага сохранены; «в существующую» → 3 шага; "
            f"FAIL_ONCE: сначала {first_states} / {calls_first} вызовов, resume: {final_states} / +{new_calls} вызов",
        )
    except Exception as exc:  # noqa: BLE001
        record(sid, name, "FAIL", f"{type(exc).__name__}: {str(exc)[:400]}")
    finally:
        try:
            context.close()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# Сценарий 9: BUTTON-OUTLINES-AND-THEMES
# ---------------------------------------------------------------------------

_BUTTON_STYLE_JS = """
(classes) => {
  const out = {};
  for (const cls of classes) { out[cls] = []; }
  const buttons = Array.from(document.querySelectorAll('button, a.btn'));
  const bodyBg = getComputedStyle(document.body).backgroundColor;
  for (const el of buttons) {
    for (const cls of classes) {
      if (!el.classList.contains(cls)) continue;
      const r = el.getBoundingClientRect();
      const cs = getComputedStyle(el);
      if (r.width <= 0 || r.height <= 0) continue;
      if (cs.visibility === 'hidden' || cs.display === 'none' || cs.opacity === '0') continue;
      out[cls].push({
        text: (el.innerText || '').trim().slice(0, 40),
        tag: el.tagName,
        borderTopWidth: cs.borderTopWidth,
        borderTopStyle: cs.borderTopStyle,
        borderTopColor: cs.borderTopColor,
        borderRightColor: cs.borderRightColor,
        backgroundColor: cs.backgroundColor,
        bodyBg,
      });
    }
  }
  return out;
}
"""


def _collect_button_styles(page) -> dict[str, list[dict[str, Any]]]:
    classes = ["btn-primary", "btn-ghost", "btn-secondary"]
    collected: dict[str, list[dict[str, Any]]] = {cls: [] for cls in classes}
    tabs = ["new", "prompt", "history", "providers", "chains"]
    for tab in tabs:
        try:
            tab_nav(page, tab)
            page.wait_for_timeout(650 if tab != "new" else 350)
            # В «Цепочках» открыть первую цепочку, чтобы появились кнопки редактора.
            if tab == "chains":
                try:
                    item = page.locator("#chains-list .chain-list-item").first
                    if item.count() and item.is_visible():
                        item.click()
                        page.wait_for_timeout(600)
                except Exception:
                    pass
            page.wait_for_timeout(200)
            data = page.evaluate(_BUTTON_STYLE_JS, classes)
            for cls in classes:
                for entry in (data.get(cls) or []):
                    entry["tab"] = tab
                    entry["theme"] = str(page.evaluate(
                        "() => document.documentElement.getAttribute('data-theme') || ''"
                    ))
                    collected[cls].append(entry)
        except Exception:
            continue
    return collected


def _check_button_styles(collected: dict[str, list[dict[str, Any]]], problems: list[str], theme: str) -> int:
    checked = 0
    for cls in ("btn-primary", "btn-ghost", "btn-secondary"):
        entries = collected.get(cls) or []
        if len(entries) < 2:
            problems.append(f"[{theme}] {cls}: видимых кнопок {len(entries)}, нужно минимум 2")
        tabs = {e.get("tab") for e in entries}
        if len(entries) >= 2 and len(tabs & {"new", "prompt", "history", "providers", "chains"}) < 2:
            problems.append(f"[{theme}] {cls}: кнопки найдены только на одной вкладке ({tabs})")
        for entry in entries:
            checked += 1
            where = f"[{theme}] {cls} «{entry.get('text')}» ({entry.get('tab')})"
            try:
                width = float(str(entry.get("borderTopWidth") or "0px").replace("px", ""))
            except ValueError:
                width = 0.0
            if width < 1.0:
                problems.append(f"{where}: borderTopWidth={entry.get('borderTopWidth')} (< 1px)")
            if str(entry.get("borderTopStyle")) != "solid":
                problems.append(f"{where}: borderTopStyle={entry.get('borderTopStyle')!r} (ожидалось solid)")
            border = str(entry.get("borderTopColor") or "")
            bg = str(entry.get("backgroundColor") or "")
            body_bg = str(entry.get("bodyBg") or "")
            if border and (border == bg):
                problems.append(f"{where}: цвет рамки совпадает с backgroundColor ({border})")
            if border and border == body_bg:
                problems.append(f"{where}: цвет рамки совпадает с фоном страницы ({border})")
    return checked


def scenario_buttons_outlines_and_themes(browser, app_url: str, mock_url: str, screenshots_dir: Path) -> None:
    sid = "BUTTON-OUTLINES-AND-THEMES"
    name = "Обводки кнопок (computed) в тёмной/дневной теме; localStorage пуст; 0 внешних запросов; скриншоты"
    problems: list[str] = []
    context, page = make_context(browser, sid, color_scheme="dark")
    checked_total = 0
    try:
        goto_app(page, app_url)
        ready, _reason = new_ui_ready(page)
        # Сгенерировать быстрый промпт: на «Новом промпте» появятся все классы кнопок.
        if ready:
            gen = generate_prompt(
                page, mock_url,
                task=TASK_TELEGRAM, model=MODEL_PRICED, quality="fast",
                expect_marker=MOCK_DRAFT_SEED,
            )
            problems.extend(gen["problems"])
        else:
            problems.append("экран «Новый промпт» не готов — не удалось собрать все классы кнопок")

        for theme, shot_name in (
            ("dark", "nextgen-ui-dark-1280.png"),
            ("light", "nextgen-ui-light-1280.png"),
        ):
            if not set_theme(page, theme):
                problems.append(f"не удалось переключить тему «{theme}»")
            page.wait_for_timeout(250)
            collected = _collect_button_styles(page)
            checked_total += _check_button_styles(collected, problems, theme)
            # Возврат на «Новый промпт» для скриншота.
            tab_nav(page, "new")
            set_theme(page, theme)
            page.wait_for_timeout(350)
            shot(page, screenshots_dir, shot_name)

        # 380×844 тёмная: без горизонтального скролла + скриншот.
        m_ctx, m_page = make_context(
            browser, sid + "-380", width=380, height=844,
            color_scheme="dark", touch=True, mobile=True,
        )
        try:
            goto_app(m_page, app_url)
            set_theme(m_page, "dark")
            for tab in ("new", "prompt", "chains"):
                if tab != "new":
                    tab_nav(m_page, tab)
                m_page.wait_for_timeout(400)
                overflow = m_page.evaluate(
                    "() => ({sw: document.documentElement.scrollWidth, iw: window.innerWidth})"
                )
                if int(overflow["sw"]) > int(overflow["iw"]) + 1:
                    problems.append(
                        f"380px ({tab}): горизонтальный скролл ({overflow['sw']} > {overflow['iw']})"
                    )
            tab_nav(m_page, "new")
            m_page.wait_for_timeout(300)
            shot(m_page, screenshots_dir, "nextgen-ui-dark-380.png")
            storage_m = m_page.evaluate(
                "() => ({ls: localStorage.length, ss: sessionStorage.length})"
            )
            if int(storage_m["ls"]) != 0:
                problems.append(f"380px: localStorage не пуст ({storage_m['ls']})")
            if int(storage_m["ss"]) != 0:
                problems.append(f"380px: sessionStorage не пуст ({storage_m['ss']})")
        finally:
            try:
                m_ctx.close()
            except Exception:
                pass

        # localStorage/sessionStorage пусты (приложение не использует storage).
        storage = page.evaluate("() => ({ls: localStorage.length, ss: sessionStorage.length})")
        if int(storage["ls"]) != 0:
            problems.append(f"localStorage не пуст: {storage['ls']}")
        if int(storage["ss"]) != 0:
            problems.append(f"sessionStorage не пуст: {storage['ss']}")

        # 0 внешних сетевых запросов за сценарий.
        external: list[str] = []
        for item in REQUESTS:
            if item.get("scenario") != sid:
                continue
            url = str(item.get("url") or "")
            if url.startswith(("data:", "blob:", "about:", "chrome:", "chrome-extension:")):
                continue
            if url.startswith(("http://", "https://", "ws://", "wss://")):
                host = (urllib.parse.urlparse(url).hostname or "").lower()
                if host not in ("127.0.0.1", "localhost"):
                    external.append(url[:160])
        if external:
            problems.append(f"внешние запросы ({len(external)}): {external[:3]}")

        errs = scenario_pageerrors(sid)
        if errs:
            problems.append("pageerror: " + "; ".join(e["message"][:160] for e in errs[:3]))

        finish(
            sid, name, problems,
            f"проверено кнопок: {checked_total}; у всех borderTopStyle=solid и borderTopWidth≥1px, "
            f"цвет рамки отличается от фона; storage пуст; внешних запросов 0; pageerror 0",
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

SCENARIO_FUNCS = {
    "ui_no_examples": scenario_ui_no_examples,
    "pro_default_2pass": scenario_pro_default_2pass,
    "fast_1pass": scenario_fast_1pass,
    "ace_improve": scenario_ace_improve,
    "versions_moved_no_error": scenario_versions_moved_no_error,
    "experiments_simplified": scenario_experiments_simplified,
    "chains_open_from_prompt": scenario_chains_open_from_prompt,
    "chains_persist_resume_add_existing": scenario_chains_persist_resume_add_existing,
    "buttons_outlines_and_themes": scenario_buttons_outlines_and_themes,
}


def run_ui(args: argparse.Namespace, app_url: str, mock_url: str,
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

    def wanted(sid: str, alias: str) -> bool:
        if not only:
            return True
        return sid.upper() in only or alias.upper() in only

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
                   "реальный браузер запущен")
            try:
                for sid, alias, func_name in SCENARIOS:
                    if not wanted(sid, alias):
                        continue
                    func = SCENARIO_FUNCS[func_name]
                    try:
                        func(browser, app_url, mock_url, screenshots_dir)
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
        description="Next-gen E2E: 2-проходный промпт, ACE, версии, «Проверка промпта», цепочки, обводки/темы.",
    )
    parser.add_argument("--smoke", action="store_true",
                        help="только smoke (mock stats/reset/fail-once), без браузера и UI")
    parser.add_argument("--strict-ui", action="store_true",
                        help="отсутствие Playwright/селекторов = FAIL")
    parser.add_argument("--only", default="",
                        help="список сценариев через запятую по id или алиасу (например NG2,NG3 или AI-FAST-1PASS)")
    parser.add_argument("--headed", action="store_true", help="показывать окно браузера")
    parser.add_argument("--keep-tmp", action="store_true", help="не удалять временный каталог")
    parser.add_argument("--screenshots-dir", default=str(DEFAULT_SCREENSHOTS),
                        help="куда сохранять скриншоты (по умолчанию docs/assets/screenshots)")
    parser.add_argument("--mock-delay-ms", type=int, default=140,
                        help="задержка mock /chat/completions в мс (по умолчанию 140)")
    return parser


def _configure_stdio() -> None:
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
    run_root = TMP_ROOT / ("nextgen_" + uuid.uuid4().hex[:8])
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

        # --- smoke (инфраструктура mock) ---
        print("=== Smoke ===", flush=True)
        run_smoke(mock_url)
        if args.smoke:
            record("UI", "Playwright UI-сценарии", "SKIP", "запуск с --smoke (только smoke/API)")
            passed = sum(1 for r in RECORDS if r["status"] == "PASS")
            failed = [r for r in RECORDS if r["status"] == "FAIL"]
            skipped = [r for r in RECORDS if r["status"] == "SKIP"]
            print("\n=== ИТОГ ===", flush=True)
            print(f"PASS: {passed} | FAIL: {len(failed)} | SKIP: {len(skipped)}", flush=True)
            for r in failed:
                print(f"  FAIL {r['id']} {r['name']} — {r['message']}", flush=True)
            for r in skipped:
                print(f"  SKIP {r['id']} {r['name']} — {r['message']}", flush=True)
            return 1 if failed else 0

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
            lambda: http_json(app_url + "/api/state", timeout=2)[0] == 200, 45.0
        )
        if not studio_ready:
            record("SETUP-2", "GEPA Studio запущен", "FAIL",
                   f"не отвечает /api/state на {app_url} (лог: {log_studio_path})")
            return 1
        record("SETUP-2", "GEPA Studio запущен", "PASS",
               f"{app_url} (data-dir: {data_dir})")

        # --- подключение mock как провайдера (API) ---
        st, saved = create_connection(app_url, mock_base, name="Mock E2E (nextgen)")
        conn_id = None
        if st == 200 and isinstance(saved, dict):
            conn_id = (saved.get("connection") or {}).get("id")
        if not conn_id:
            record("SETUP-4", "Подключение mock для UI", "FAIL",
                   f"/api/connections/save → {st}: {json.dumps(saved, ensure_ascii=False)[:200]}")
        else:
            record("SETUP-4", "Подключение mock для UI", "PASS",
                   f"connection_id={conn_id}; primary={MODEL_PRICED}; max_retries=0; "
                   f"модели: {MODEL_PRICED} (0.5/1.5), {MODEL_ZAI}, codestral-2508")
            print("=== UI (Playwright Python) ===", flush=True)
            run_ui(args, app_url, mock_url, screenshots_dir)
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
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
