#!/usr/bin/env python
"""Master UX E2E: локальный mock OpenAI + локальный GEPA Studio + Playwright.

Что делает скрипт
-----------------
1. Поднимает ``scripts/e2e/mock_openai.py`` на свободном порту 127.0.0.1.
2. Поднимает локальный экземпляр GEPA Studio (``python -m gepa_studio.app``)
   на свободном порту с ВРЕМЕННЫМ ``--data-dir`` под ``.test_tmp/`` и
   ``--enable-live --secret-store file``. Реальные ключи не используются и не
   передаются: в форме вводится тестовый ``test-secret-key-123``.
3. Smoke-проверки (всегда):
   * mock отвечает, модели парсятся реальным ``normalize_model_details``
     (контекст/цены/vision/audio);
   * mock ``/chat/completions`` отвечает валидным JSON для анализатора/GEPA;
   * mock отклоняет ``wrong-key`` (401) и НЕ эхо-ит ключ в тексте ошибки;
   * GEPA Studio стартует: ``/`` и ``/api/state`` доступны;
   * цепочка «студия → mock» через ``POST /api/connections/test`` находит 5
     моделей, не сохраняя подключение и не светя ключ;
   * гашение дочерних процессов в ``finally``.
4. UI-сценарии (Playwright, реальный Chrome → fallback Edge):
   запускает встроенный Node-раннер (``NODE_PATH`` с глобальным playwright),
   потому что Python-пакет ``playwright`` в .venv не установлен. Если Node-
   playwright недоступен — UI честно помечается SKIP (в ``--strict-ui`` FAIL).
5. Печатает PASS/FAIL/SKIP-отчёт и возвращает ненулевой код при любом FAIL.

Сценарии (см. также ``.bb/tmp/fleet/w3-handoff.md``):
   S1 подключение: тест → выбор моделей фильтром → primary → одна зелёная карточка;
   S2 ручной Model ID по Enter (отмечен, primary, без дублей);
   S3 инлайн-редактирование карточки на месте (scrollY ±5px, primary, «Отмена»);
   S4 инлайн-цена per-model (PATCH, бейдж «Цена не указана» исчезает, сосед не тронут);
   S5 каталог провайдеров: Mistral «Подключено» по реальному подключению;
   S6 темы/FOUC: dark при color_scheme=dark, кнопки, reload/cookie, «Как в системе»,
      пустые storage, color-scheme у select, нет overflow на 1280/380;
   S7 экран «Новый промпт»: placeholder, «Дополнительно», вопросы, ответ →
      user_facts, готовый промпт, копия/улучшение/сохранение, 12 скриншотов;
   S8 глобально: ключа нет в HTML/storage, pageerror = 0.

Запуск::

    ./.venv/Scripts/python.exe scripts/e2e/test_master_ux.py
    ./.venv/Scripts/python.exe scripts/e2e/test_master_ux.py --no-ui
    ./.venv/Scripts/python.exe scripts/e2e/test_master_ux.py --strict-ui
    ./.venv/Scripts/python.exe scripts/e2e/test_master_ux.py --only S1,S3
    ./.venv/Scripts/python.exe scripts/e2e/test_master_ux.py --headed --keep-tmp

На Wave 1 (старый UI) smoke проходит, UI-сценарии честно SKIP-аются, пока нет
новых ``data-testid``/переключателя тем. После интеграции UI координатор
запускает скрипт (при необходимости с ``--strict-ui``).
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Optional

ROOT = Path(__file__).resolve().parents[2]
MOCK_SCRIPT = Path(__file__).resolve().parent / "mock_openai.py"
TEST_TMP = ROOT / ".test_tmp"
DEFAULT_SCREENSHOTS = ROOT / "docs" / "assets" / "screenshots"

TEST_KEY = "test-secret-key-123"
EXPECTED_MODELS = (
    "codestral-2508",
    "zai-glm-5-3-flash",
    "glm-vision-test",
    "whisper-audio-test",
    "priced-model-1",
    # аддитивные фикстуры фильтра чатовых моделей (2026-12-26)
    "deepseek-v4-1-flash-1017",
    "mistral-5-flash",
    "mistral-5-nano",
    "mistral-embed",
    "mistral-ocr-4",
)

# ---------------------------------------------------------------------------
# Отчёт
# ---------------------------------------------------------------------------

RECORDS: list[dict[str, str]] = []


def record(rid: str, name: str, status: str, message: str = "") -> None:
    RECORDS.append({"id": rid, "name": name, "status": status, "message": message})
    print(f"[{status}] {rid} {name}" + (f" — {message}" if message else ""), flush=True)


def check(rid: str, name: str, condition: bool, message: str = "") -> bool:
    record(rid, name, "PASS" if condition else "FAIL", message)
    return bool(condition)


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
# Smoke-проверки
# ---------------------------------------------------------------------------

def run_smoke(mock_url: str, mock_base: str, app_url: str) -> None:
    # S1: mock жив
    status, health = http_json(mock_url + "/health", timeout=5)
    check(
        "SMOKE-1", "mock-сервер отвечает /health",
        status == 200 and isinstance(health, dict) and health.get("ok") is True,
        f"status={status}",
    )
    if status != 200:
        return

    auth = {"Authorization": f"Bearer {TEST_KEY}"}

    # S2: список моделей + реальный парсер приложения
    status, raw = http_request(mock_url + "/v1/models", headers=auth, timeout=5)
    parsed_ok = False
    parse_note = ""
    if status == 200:
        try:
            body = json.loads(raw)
            data = body.get("data") or []
            first_id = data[0].get("id") if data else None
            sys.path.insert(0, str(ROOT / "src"))
            from gepa_studio.providers.openai_compatible import (  # noqa: PLC0415
                normalize_model_details,
            )
            details = {d["model_id"]: d for d in normalize_model_details(data)}
            problems: list[str] = []
            if first_id != "codestral-2508":
                problems.append(f"первая модель в ответе: {first_id}")
            if set(details) != set(EXPECTED_MODELS):
                problems.append(f"состав моделей: {sorted(details)}")
            cod = details.get("codestral-2508", {})
            if cod.get("context_window") != 256000:
                problems.append(f"codestral context={cod.get('context_window')}")
            if cod.get("price_input_per_1m") is not None:
                problems.append("у codestral не должно быть цены")
            zai = details.get("zai-glm-5-3-flash", {})
            if zai.get("context_window") != 1048576:
                problems.append(f"zai context={zai.get('context_window')}")
            vis = details.get("glm-vision-test", {})
            if not ({"vision", "input:image"} & set(vis.get("capabilities") or [])):
                problems.append(f"vision не определяется: {vis.get('capabilities')}")
            aud = details.get("whisper-audio-test", {})
            if not ({"audio", "input:audio"} & set(aud.get("capabilities") or [])):
                problems.append(f"audio не определяется: {aud.get('capabilities')}")
            pr = details.get("priced-model-1", {})
            if (pr.get("price_input_per_1m"), pr.get("price_output_per_1m")) != (0.5, 1.5):
                problems.append(f"цена priced-model-1: {pr.get('price_input_per_1m')}/{pr.get('price_output_per_1m')}")
            if pr.get("context_window") != 64000:
                problems.append(f"priced-model-1 context={pr.get('context_window')}")
            parsed_ok = not problems
            parse_note = "; ".join(problems)
        except Exception as exc:  # noqa: BLE001
            parse_note = f"{type(exc).__name__}: {exc}"
    else:
        parse_note = f"/v1/models → HTTP {status}"
    check(
        "SMOKE-2", "mock /v1/models парсится реальным normalize_model_details",
        parsed_ok,
        parse_note or "10 моделей: контекст, цены, vision, audio, порядок",
    )

    # S3: /chat/completions — валидные ответы под парсеры приложения
    def chat(content: str) -> tuple[int, Any]:
        return http_json(
            mock_url + "/v1/chat/completions",
            method="POST",
            payload={"model": "zai-glm-5-3-flash", "messages": [{"role": "user", "content": content}]},
            headers=auth,
            timeout=10,
        )

    def chat_text(value: Any) -> str:
        """Нормализовать content: строка или список чанков thinking+text (GLM)."""
        if isinstance(value, str):
            return value
        if isinstance(value, list):
            return "".join(
                str(part.get("text") or "")
                for part in value
                if isinstance(part, dict) and part.get("type") == "text"
            )
        return ""

    chat_ok = True
    chat_notes: list[str] = []
    try:
        st, body = chat(
            "Ты — анализатор задач для студии промпт-инжиниринга.\n"
            "Запрос пользователя:\nНужен промпт для поста в Telegram про кофе."
        )
        content = chat_text(body["choices"][0]["message"]["content"]) if st == 200 else ""
        parsed = json.loads(content)
        if parsed.get("goal") is None or "audience" not in parsed:
            chat_ok = False
            chat_notes.append("анализатор: некорректная схема")
        st, body = chat(
            "Ты — генератор исходных (seed) промптов.\n"
            "Запрошенные виды артефактов: text_prompt (Текстовый промпт)\n"
            "Исходный запрос пользователя: Пост про кофе\nЦель: пост в Telegram"
        )
        content = chat_text(body["choices"][0]["message"]["content"]) if st == 200 else ""
        seed = json.loads(content)
        if not seed.get("prompt_text") or not isinstance(seed.get("parts"), list):
            chat_ok = False
            chat_notes.append("seed-генератор: нет prompt_text/parts")
        st, body = chat(
            "Your task is to write a new instruction for the assistant.\n"
            "```\nСтарый промпт\n```\nProvide the new instructions within ``` blocks."
        )
        content = chat_text(body["choices"][0]["message"]["content"]) if st == 200 else ""
        if "```" not in content or "Старый промпт" not in content:
            chat_ok = False
            chat_notes.append("рефлексия GEPA: неожиданный формат")
    except Exception as exc:  # noqa: BLE001
        chat_ok = False
        chat_notes.append(f"{type(exc).__name__}: {exc}")
    check(
        "SMOKE-3", "mock /chat/completions даёт валидные ответы (анализатор/seed/рефлексия)",
        chat_ok, "; ".join(chat_notes) or "JSON-схемы совпадают с парсерами",
    )

    # S4: неверный ключ → 401, без эха ключа
    st, text = http_request(
        mock_url + "/v1/models",
        headers={"Authorization": "Bearer wrong-key"},
        timeout=5,
    )
    check(
        "SMOKE-4", "mock отклоняет wrong-key (401) без эха ключа",
        st == 401 and "wrong-key" not in text,
        f"status={st}",
    )

    # S5: студия стартует
    st, html = http_request(app_url + "/", timeout=10)
    page_ok = st == 200 and "<html" in html.lower()
    st_state, state = http_json(app_url + "/api/state", timeout=10)
    state_ok = (
        st_state == 200
        and isinstance(state, dict)
        and state.get("app") == "GEPA-Prompt-Studio-RU"
        and state.get("live_calls_enabled") is True
        and state.get("demo_mode") is False
    )
    check(
        "SMOKE-5", "GEPA Studio стартует: / и /api/state доступны",
        page_ok and state_ok,
        f"/ → {st}; /api/state → {st_state}; live_calls_enabled="
        f"{state.get('live_calls_enabled') if isinstance(state, dict) else '?'}",
    )

    # S6: цепочка студия → mock через /api/connections/test (без сохранения)
    hdrs = {"X-Studio-Request": "1"}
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
    ok = st == 200 and isinstance(body, dict) and body.get("ok") is True
    note = f"status={st}"
    if ok:
        ids = {m.get("model_id") for m in (body.get("models") or [])}
        caps_vis = set()
        caps_audio = set()
        prices: dict[str, tuple] = {}
        for m in body.get("models") or []:
            caps = set(m.get("capabilities") or [])
            if m.get("model_id") == "glm-vision-test":
                caps_vis = caps
            if m.get("model_id") == "whisper-audio-test":
                caps_audio = caps
            prices[m.get("model_id")] = (
                m.get("price_input_per_1m"), m.get("price_output_per_1m")
            )
        problems: list[str] = []
        if ids != set(EXPECTED_MODELS):
            problems.append(f"models={sorted(ids)}")
        if not ({"vision", "input:image"} & caps_vis):
            problems.append(f"vision caps={sorted(caps_vis)}")
        if not ({"audio", "input:audio"} & caps_audio):
            problems.append(f"audio caps={sorted(caps_audio)}")
        if prices.get("priced-model-1") != (0.5, 1.5):
            problems.append(f"priced-model-1={prices.get('priced-model-1')}")
        if prices.get("zai-glm-5-3-flash") != (None, None):
            problems.append(f"zai price={prices.get('zai-glm-5-3-flash')}")
        if TEST_KEY in text:
            problems.append("ключ найден в ответе API")
        ok = not problems
        note = "; ".join(problems) or f"10 моделей, meta: vision/audio/цена распознаны; ключ не в ответе"
    else:
        note = f"status={st}; body={text[:200]}"
    check("SMOKE-6", "GEPA Studio → mock: /api/connections/test находит 10 моделей", ok, note)

    # S7: ошибка неверного ключа через студию — без утечки ключа
    st, body = http_json(
        app_url + "/api/connections/test",
        method="POST",
        payload={
            "base_url": mock_base,
            "api_key": "wrong-key",
            "provider": "custom",
            "auth_type": "bearer",
        },
        headers=hdrs,
        timeout=20,
    )
    text = json.dumps(body, ensure_ascii=False)
    bad_key_ok = (
        st in (200, 400, 401, 502)
        and "wrong-key" not in text
        and (body.get("ok") is False if isinstance(body, dict) and "ok" in body else True)
    )
    check(
        "SMOKE-7", "неверный ключ: ошибка честная, ключ не утекает в ответ",
        bad_key_ok, f"status={st}",
    )

    # S8: smoke ничего не сохранил
    st, conns = http_json(app_url + "/api/connections", timeout=10)
    saved = conns.get("connections") if isinstance(conns, dict) else None
    check(
        "SMOKE-8", "smoke не создаёт подключений (чистый data-dir для UI)",
        st == 200 and saved == [], f"connections={0 if saved == [] else saved}",
    )


# ---------------------------------------------------------------------------
# Node-раннер Playwright (встроен, чтобы не плодить файлы вне владения W3)
# ---------------------------------------------------------------------------

NODE_RUNNER = r"""
'use strict';
const fs = require('fs');
const path = require('path');

function sleep(ms) { return new Promise(r => setTimeout(r, ms)); }

const CFG = JSON.parse(process.env.MOCK_E2E_CFG || '{}');
const APP = CFG.appUrl;
const MOCK_BASE = CFG.mockBaseUrl;
const KEY = CFG.testKey || 'test-secret-key-123';
const SHOTS = CFG.screenshotsDir;
const STRICT = !!CFG.strictUi;
const HEADED = !!CFG.headed;
const ONLY = Array.isArray(CFG.only) ? CFG.only.map(String) : [];

const pageErrors = [];
const consoleErrors = [];
const background401 = [];
const leaks = [];

const sel = {
  baseUrl: '[data-testid="conn-base-url"], #conn-base-url',
  apiKey: '[data-testid="conn-api-key"], #conn-api-key',
  testBtn: '[data-testid="conn-test-btn"], #btn-test-connection, button:has-text("Проверить и найти модели"), button:has-text("Тест подключения")',
  filter: '[data-testid="model-filter"], #conn-model-filter',
  rows: '[data-testid="model-row"], .model-picker .model-row',
  rowBy: id => '[data-testid="model-row"][data-model-id="' + id + '"], .model-picker .model-row[data-model-id="' + id + '"]',
  selectedCount: '[data-testid="selected-count"], .selected-count, .model-picker-count',
  selectedChips: '[data-testid="selected-chips"], .selected-chips',
  saveBtn: '[data-testid="conn-save-btn"], #btn-save-and-use, button:has-text("Сохранить и использовать")',
  cards: '.connection-card',
  cardEdit: '[data-testid="card-edit-btn"], button:has-text("Изменить")',
  inlineEditor: '.card-inline-editor',
  cardSave: '[data-testid="card-save-btn"], .card-inline-editor button:has-text("Сохранить")',
  cardCancel: '[data-testid="card-cancel-btn"], .card-inline-editor button:has-text("Отмена")',
  priceBadgeUnknown: '[data-testid="price-unknown-badge"], .price-badge.is-unknown, .price-unknown',
  priceInput: '[data-testid="price-input"]',
  priceOutput: '[data-testid="price-output"]',
  priceSave: '[data-testid="price-save-btn"], .model-row-prices button, button:has-text("Сохранить цену")',
  providerCatalog: '[data-testid="provider-catalog"], #providers-catalog',
  providerCard: p => '[data-testid="provider-card"][data-provider="' + p + '"], #providers-catalog .provider-card[data-provider="' + p + '"]',
  providerSettings: '[data-testid="provider-settings-btn"], button:has-text("Настроить"), button:has-text("Настройки")',
  themeBtn: v => {
    const text = v === 'light' ? 'Дневная' : (v === 'dark' ? 'Ночная' : 'Как в системе');
    return '[data-testid="theme-btn-' + v + '"], .theme-switch [data-theme-value="' + v + '"], button:has-text("' + text + '")';
  },
  requestText: '[data-testid="request-text"], #request-text',
  analyzeBtn: '[data-testid="analyze-btn"], #btn-submit-task, button:has-text("Разобрать задачу"), button:has-text("Отправить на анализ")',
  questionCard: '[data-testid="question-card"], .question-card',
  answersContinue: '[data-testid="answers-continue-btn"]',
  promptResult: '[data-testid="prompt-result"], .prompt-result',
  promptOutput: '[data-testid="prompt-output"], #prompt-output, .prompt-output',
  promptCopy: '[data-testid="prompt-copy-btn"], button:has-text("Скопировать")',
  promptImprove: '[data-testid="prompt-improve-btn"], button:has-text("Улучшить")',
  promptSave: '[data-testid="prompt-save-btn"], button:has-text("Сохранить")',
  promptVersions: '[data-testid="prompt-version"], .version-list .version-card',
  promptVersionsBox: '[data-testid="prompt-versions"], .version-list',
  budgetConfirm: '[data-testid="budget-confirm-btn"], .budget-confirm button.btn-primary',
  manualInput: '[data-testid="manual-model-id"], #conn-manual-model-id',
  manualAdd: '[data-testid="manual-model-add"], #btn-add-manual-model, button:has-text("Добавить")',
};

const REQUEST_TEXT = 'Нужен промпт, который превращает черновик в аккуратный пост для Telegram.';
const ANSWER_TEXT = 'Аудитория — предприниматели малого бизнеса; формат — пост с заголовком и короткими абзацами.';

function emit(id, name, status, message) {
  const m = String(message == null ? '' : message).replace(/\r?\n/g, ' ').slice(0, 900);
  console.log('SCENARIO|' + id + '|' + name + '|' + status + '|' + m);
}

function skipOrFail(id, name, message) {
  if (STRICT) {
    emit(id, name, 'FAIL', message + ' [strict-ui: должно работать после интеграции]');
  } else {
    emit(id, name, 'SKIP', message + ' [ждёт интеграции UI; strict-ui превратит в FAIL]');
  }
}

function assert(cond, message) {
  if (!cond) throw new Error(message);
}

function only(id) {
  return ONLY.length === 0 || ONLY.includes(String(id));
}

async function shot(page, filename) {
  try {
    fs.mkdirSync(SHOTS, { recursive: true });
    await page.screenshot({ path: path.join(SHOTS, filename), fullPage: true });
    return true;
  } catch (e) {
    return false;
  }
}

async function launch() {
  let playwright;
  try {
    playwright = require('playwright');
  } catch (e) {
    return { error: 'node playwright недоступен: ' + String(e && e.message || e) };
  }
  const { chromium } = playwright;
  const errors = [];
  for (const channel of ['chrome', 'msedge']) {
    try {
      const browser = await chromium.launch({ channel, headless: !HEADED });
      return { browser, channel };
    } catch (e) {
      errors.push(channel + ': ' + String(e && e.message || e).slice(0, 160));
    }
  }
  return { error: 'не удалось запустить Chrome/Edge: ' + errors.join(' | ') };
}

async function makeContext(browser, opts) {
  const o = opts || {};
  const context = await browser.newContext({
    viewport: { width: o.width || 1280, height: o.height || 900 },
    colorScheme: o.colorScheme || 'light',
    locale: 'ru-RU',
  });
  if (o.cookies) {
    try { await context.addCookies(o.cookies); } catch (e) { /* ignore */ }
  }
  const page = await context.newPage();
  page.__scenario = o.scenario || 'global';
  page.on('pageerror', err => {
    pageErrors.push({ scenario: page.__scenario, message: String(err && err.message || err).slice(0, 400) });
  });
  page.on('console', msg => {
    if (msg.type() === 'error') {
      consoleErrors.push({ scenario: page.__scenario, text: msg.text().slice(0, 300) });
    }
  });
  page.on('response', res => {
    if (res.status() === 401) background401.push({ scenario: page.__scenario, url: res.url() });
  });
  return { context, page };
}

async function gotoApp(page) {
  await page.goto(APP + '/', { waitUntil: 'domcontentloaded', timeout: 30000 });
  await page.waitForTimeout(300);
}

async function gotoSection(page, name) {
  const link = page.locator('[data-testid="nav-' + name + '"], [data-nav-link="' + name + '"]').first();
  if (await link.count()) {
    await link.click().catch(() => {});
    await page.waitForTimeout(250);
  }
}

async function api(page, method, pathname, body) {
  const headers = { 'X-Studio-Request': '1' };
  const opts = { method, headers };
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    opts.data = body;
  }
  const res = await page.request.fetch(APP + pathname, opts);
  let json = null;
  try { json = await res.json(); } catch (e) { json = null; }
  return { status: res.status(), json };
}

async function navNames(page) {
  return page.locator('[data-nav-link], [data-testid^="nav-"]').evaluateAll(els => els.map(e => ({
    name: e.getAttribute('data-nav-link') || (e.getAttribute('data-testid') || '').replace(/^nav-/, ''),
    text: (e.textContent || '').trim(),
  })));
}

function luminance(rgb) {
  const m = /rgba?\(([^)]+)\)/.exec(rgb || '');
  if (!m) return null;
  const p = m[1].split(',').map(s => parseFloat(s.trim()));
  if (p.length < 3 || p.some(v => Number.isNaN(v))) return null;
  return 0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2];
}

// ---------------------------------------------------------------------------
// S2 — ручной Model ID (идёт до S1, ничего не сохраняет)
// ---------------------------------------------------------------------------
async function scenario2(browser) {
  const id = 'S2', name = 'Ручной Model ID (Enter, отмечен, primary, без дублей)';
  const { context, page } = await makeContext(browser, { scenario: id });
  try {
    await gotoApp(page);
    await gotoSection(page, 'providers');
    const base = page.locator(sel.baseUrl).first();
    if (!(await base.count())) { skipOrFail(id, name, 'нет поля Base URL'); return; }
    await base.fill(MOCK_BASE);
    await page.locator(sel.apiKey).first().fill(KEY);
    const rowsP = page.waitForSelector(sel.rows, { timeout: 25000 }).then(() => true).catch(() => false);
    await page.locator(sel.testBtn).first().click();
    if (!(await rowsP)) { skipOrFail(id, name, 'строки моделей с data-testid=model-row не появились (новый пикер не интегрирован)'); return; }
    await page.waitForTimeout(300);
    const manual = page.locator(sel.manualInput).first();
    if (!(await manual.count())) { skipOrFail(id, name, 'нет поля ручного Model ID (data-testid=manual-model-id)'); return; }
    const rows = page.locator(sel.rows);
    const before = await rows.count();
    await manual.fill('manual-model-42');
    await manual.press('Enter');
    await page.waitForTimeout(400);
    const target = page.locator(sel.rowBy('manual-model-42'));
    const cnt = await target.count();
    assert(cnt === 1, 'строка manual-model-42 должна быть ровно одна, найдено ' + cnt);
    assert(await target.locator('input[type="checkbox"]').first().isChecked(), 'manual-model-42 не отмечена');
    const radio = target.locator('input[type="radio"]').first();
    if (!(await radio.count())) { skipOrFail(id, name, 'нет radio «Основная» у строки модели'); return; }
    assert(await radio.isChecked(), 'manual-model-42 должна получить primary (primary ещё не выбран)');
    const after = await rows.count();
    assert(after === before + 1, 'строк должно стать на одну больше: ' + before + ' → ' + after);
    // повторный Enter с тем же ID — без дублей
    await manual.fill('manual-model-42');
    await manual.press('Enter');
    await page.waitForTimeout(300);
    assert(await page.locator(sel.rowBy('manual-model-42')).count() === 1, 'повторный ввод дал дубликат строки');
    // вторая ручная модель при уже выбранном primary — отмечена, но primary не перехватывает
    await manual.fill('manual-model-43');
    await manual.press('Enter');
    await page.waitForTimeout(300);
    const row43 = page.locator(sel.rowBy('manual-model-43'));
    assert(await row43.count() === 1, 'manual-model-43 не появилась');
    assert(await row43.locator('input[type="checkbox"]').first().isChecked(), 'manual-model-43 не отмечена');
    const radio43 = row43.locator('input[type="radio"]').first();
    if (await radio43.count()) {
      assert(!(await radio43.isChecked()), 'manual-model-43 перехватила primary, хотя primary уже выбран');
    }
    emit(id, name, 'PASS', 'manual-model-42 добавлена по Enter, отмечена и primary; повтор без дублей; строк ' + before + '→' + after);
  } catch (e) {
    emit(id, name, 'FAIL', String(e && e.message || e));
  } finally {
    await context.close().catch(() => {});
  }
}

// ---------------------------------------------------------------------------
// S1 — подключение: тест, выбор моделей, фильтр/чипсы, primary, одна карточка
// ---------------------------------------------------------------------------
async function scenario1(browser) {
  const id = 'S1', name = 'Подключение: тест моделей, фильтр/чипсы, primary, одна зелёная карточка';
  const { context, page } = await makeContext(browser, { scenario: id });
  try {
    await gotoApp(page);
    await gotoSection(page, 'providers');
    const base = page.locator(sel.baseUrl).first();
    if (!(await base.count())) { skipOrFail(id, name, 'нет формы подключения'); return; }
    if (!(await page.locator(sel.selectedCount).count()) && !(await page.locator(sel.selectedChips).count())) {
      skipOrFail(id, name, 'нет счётчика/чипсов выбранных моделей (data-testid=selected-count/selected-chips)');
      return;
    }
    await base.fill(MOCK_BASE);
    await page.locator(sel.apiKey).first().fill(KEY);
    const testP = page.waitForResponse(r => r.url().includes('/api/connections/test') && r.request().method() === 'POST', { timeout: 25000 });
    await page.locator(sel.testBtn).first().click();
    const testResp = await testP;
    assert(testResp.status() === 200, 'POST /api/connections/test вернул ' + testResp.status());
    await page.waitForSelector(sel.rows, { timeout: 25000 });
    await page.waitForTimeout(400);

    const ids = await page.locator(sel.rows).evaluateAll(els => els.map(e => e.getAttribute('data-model-id')));
    if (ids.some(x => !x)) { skipOrFail(id, name, 'у строк моделей нет data-model-id'); return; }
    for (const m of ['codestral-2508', 'zai-glm-5-3-flash', 'glm-vision-test', 'whisper-audio-test', 'priced-model-1']) {
      assert(ids.includes(m), 'в списке нет модели ' + m + ' (ids=' + ids.join(',') + ')');
    }
    // Ни одна модель не отмечена заранее, primary никто
    const cbs = await page.locator(sel.rows + ' input[type="checkbox"]').evaluateAll(els => els.map(e => e.checked));
    assert(cbs.length >= 5, 'чекбоксов меньше, чем моделей: ' + cbs.length);
    assert(cbs.every(v => v === false), 'предвыбранные чекбоксы: ' + JSON.stringify(cbs));
    const radios = await page.locator(sel.rows + ' input[type="radio"]').evaluateAll(els => els.map(e => ({
      checked: e.checked, name: e.getAttribute('name') || '',
    })));
    if (radios.length === 0) { skipOrFail(id, name, 'нет radio «Основная» (name="primary-model-...")'); return; }
    assert(radios.every(r => r.checked === false), 'предвыбранная «Основная»: ' + JSON.stringify(radios));
    assert(radios.every(r => /^primary-model-/.test(r.name)), 'radio name должен начинаться с primary-model-, есть: ' + radios.map(r => r.name).join(','));

    // Фильтр скрывает выбранную: чипсы «Выбрано: 2», primary не подменяется codestral
    const filter = page.locator(sel.filter).first();
    await filter.fill('');
    await page.waitForTimeout(150);
    await page.locator(sel.rowBy('codestral-2508')).locator('input[type="checkbox"]').first().check();
    await page.locator(sel.rowBy('zai-glm-5-3-flash')).locator('input[type="checkbox"]').first().check();
    await page.waitForTimeout(200);
    const countText = (await page.locator(sel.selectedCount).first().innerText().catch(() => '')).trim();
    assert(/2/.test(countText), 'счётчик должен показывать «Выбрано: 2», получено: "' + countText + '"');
    await filter.fill('glm');
    await page.waitForTimeout(300);
    const codVisible = await page.locator(sel.rowBy('codestral-2508')).first().isVisible().catch(() => false);
    assert(!codVisible, 'строка codestral-2508 должна быть скрыта фильтром glm');
    const chipsText = await page.locator(sel.selectedChips).first().innerText().catch(() => '');
    assert(chipsText.includes('codestral-2508') && chipsText.includes('zai-glm-5-3-flash'),
      'чипсы должны показывать обе выбранные модели (включая скрытую фильтром): "' + chipsText.replace(/\s+/g, ' ') + '"');
    const anyPrimary = await page.locator(sel.rows + ' input[type="radio"]').evaluateAll(els => els.some(e => e.checked));
    assert(!anyPrimary, 'primary назначился автоматически (например, первой строкой codestral-2508)');

    // снять выбор и выбрать priced-model-1 + zai + glm-vision-test
    await filter.fill('');
    await page.waitForTimeout(200);
    await page.locator(sel.rowBy('codestral-2508')).locator('input[type="checkbox"]').first().uncheck();
    await page.locator(sel.rowBy('zai-glm-5-3-flash')).locator('input[type="checkbox"]').first().uncheck();
    await page.waitForTimeout(150);
    await page.locator(sel.rowBy('priced-model-1')).locator('input[type="checkbox"]').first().check();
    await filter.fill('glm');
    await page.waitForTimeout(250);
    await page.locator(sel.rowBy('zai-glm-5-3-flash')).locator('input[type="checkbox"]').first().check();
    await page.locator(sel.rowBy('glm-vision-test')).locator('input[type="checkbox"]').first().check();
    await page.locator(sel.rowBy('zai-glm-5-3-flash')).locator('input[type="radio"]').first().check();
    await page.waitForTimeout(200);

    const saveP = page.waitForResponse(r => r.url().includes('/api/connections/save') && r.request().method() === 'POST', { timeout: 25000 });
    await page.locator(sel.saveBtn).first().click();
    const saveResp = await saveP;
    assert(saveResp.status() === 200, 'POST /api/connections/save вернул ' + saveResp.status());
    await page.waitForTimeout(700);

    const cards = page.locator(sel.cards);
    const cardCount = await cards.count();
    assert(cardCount === 1, 'ожидалась ровно 1 карточка подключения, найдено ' + cardCount);

    const conns = await api(page, 'GET', '/api/connections');
    assert(conns.status === 200, '/api/connections → ' + conns.status);
    const list = (conns.json && conns.json.connections) || [];
    assert(list.length === 1, 'в /api/connections должно быть 1 подключение, есть ' + list.length);
    const connId = list[0].id;
    const modelsRes = await api(page, 'GET', '/api/models?connection_id=' + encodeURIComponent(connId));
    const models = (modelsRes.json && modelsRes.json.models) || [];
    const primaries = models.filter(m => m.is_primary);
    assert(primaries.length === 1, 'primary должна быть ровно одна, есть ' + primaries.length);
    assert(primaries[0].model_id === 'zai-glm-5-3-flash', 'primary = ' + primaries[0].model_id + ', ожидалась zai-glm-5-3-flash');

    const card = cards.first();
    const hasClass = await card.evaluate(e => e.classList.contains('is-connected'));
    const pill = card.locator('.status-pill').first();
    const pillText = (await pill.count()) ? (await pill.innerText().catch(() => '')) : '';
    const hasPill = pillText.includes('Подключено');
    const visual = await card.evaluate(e => {
      const cs = getComputedStyle(e);
      return {
        borderLeft: cs.borderLeftColor, borderTop: cs.borderTopColor,
        shadow: cs.boxShadow, outlineWidth: cs.outlineWidth, outlineColor: cs.outlineColor,
      };
    });
    const shadowOn = visual.shadow && visual.shadow !== 'none';
    const borderOn = visual.borderLeft && visual.borderLeft !== 'rgba(0, 0, 0, 0)' && visual.borderLeft !== 'rgb(0, 0, 0)';
    const outlineOn = visual.outlineWidth && visual.outlineWidth !== '0px' && visual.outlineColor !== 'rgba(0, 0, 0, 0)';
    assert(hasClass, 'у карточки нет класса .is-connected');
    assert(hasPill, 'у карточки нет бейджа «Подключено»: "' + pillText.trim() + '"');
    assert(shadowOn || borderOn || outlineOn,
      'нет видимого зелёного оформления: border=' + visual.borderLeft + ' shadow=' + visual.shadow);

    const html = await page.evaluate(() => document.documentElement.outerHTML);
    if (html.includes(KEY)) leaks.push({ scenario: id, where: 'outerHTML после сохранения' });
    assert(!html.includes(KEY), 'ключ найден в HTML страницы после сохранения');
    await shot(page, 'master-cards-connected-1280.png');
    emit(id, name, 'PASS', '5 моделей без предвыбора; фильтр/чипсы «Выбрано: 2»; primary=zai-glm-5-3-flash; карточек=1; зелёная карточка; ключа в HTML нет');
  } catch (e) {
    emit(id, name, 'FAIL', String(e && e.message || e));
  } finally {
    await context.close().catch(() => {});
  }
}

// ---------------------------------------------------------------------------
// S3 — инлайн-редактирование карточки на месте
// ---------------------------------------------------------------------------
async function scenario3(browser) {
  const id = 'S3', name = 'Инлайн-редактирование карточки на месте (scrollY ±5, primary, «Отмена»)';
  const { context, page } = await makeContext(browser, { scenario: id });
  try {
    await gotoApp(page);
    await gotoSection(page, 'providers');
    const cards = page.locator(sel.cards);
    const cardCount0 = await cards.count();
    if (cardCount0 === 0) { skipOrFail(id, name, 'нет сохранённой карточки подключения (S1 не выполнен?)'); return; }
    const card = cards.first();
    const editBtn = card.locator(sel.cardEdit).first();
    if (!(await editBtn.count())) { skipOrFail(id, name, 'нет кнопки «Изменить» внутри .connection-card (data-testid=card-edit-btn)'); return; }
    await card.scrollIntoViewIfNeeded();
    await page.waitForTimeout(350);
    const yBefore = await page.evaluate(() => window.scrollY);
    await editBtn.click();
    await page.waitForTimeout(350);
    assert(await card.evaluate(e => !!e.querySelector('.card-inline-editor')), 'редактор .card-inline-editor должен быть ВНУТРИ карточки .connection-card');
    assert(await card.locator(sel.inlineEditor).count() === 1, 'внутри карточки должен быть ровно один .card-inline-editor');
    const yAfter = await page.evaluate(() => window.scrollY);
    assert(Math.abs(yAfter - yBefore) <= 5, 'scrollY изменился при открытии редактора: ' + yBefore + ' → ' + yAfter);
    const topEditing = await page.evaluate(() => {
      const form = document.querySelector('[data-testid="connection-form"], #connection-form');
      if (!form) return false;
      return form.classList.contains('is-editing') || form.getAttribute('data-editing') === 'true' || !!form.querySelector('.card-inline-editor');
    });
    assert(!topEditing, 'верхняя форма переключилась в режим редактирования');

    const rowOther = card.locator(sel.rowBy('glm-vision-test'));
    const radioOther = rowOther.locator('input[type="radio"]').first();
    assert(await rowOther.count() > 0 && await radioOther.count() > 0, 'в редакторе нет строки/radio glm-vision-test (выбрана в S1)');
    await radioOther.check();
    await page.waitForTimeout(200);
    const saveBtn = card.locator(sel.cardSave).first();
    if (!(await saveBtn.count())) { skipOrFail(id, name, 'нет кнопки «Сохранить» в инлайн-редакторе (data-testid=card-save-btn)'); return; }
    const saveP = page.waitForResponse(r => /\/api\/connections/.test(r.url()) && ['POST', 'PATCH', 'PUT'].includes(r.request().method()), { timeout: 25000 }).catch(() => null);
    await saveBtn.click();
    await saveP;
    await page.waitForTimeout(800);
    const cardCount1 = await page.locator(sel.cards).count();
    assert(cardCount1 === cardCount0, 'количество карточек изменилось: ' + cardCount0 + ' → ' + cardCount1);
    const conns = await api(page, 'GET', '/api/connections');
    const connId = conns.json.connections[0].id;
    let modelsRes = await api(page, 'GET', '/api/models?connection_id=' + encodeURIComponent(connId));
    let prim = (modelsRes.json.models || []).filter(m => m.is_primary);
    assert(prim.length === 1 && prim[0].model_id === 'glm-vision-test', 'после сохранения primary = ' + (prim[0] && prim[0].model_id));
    const pillText = await page.locator(sel.cards).first().locator('.status-pill').first().innerText().catch(() => '');
    assert(pillText.includes('Подключено'), 'после сохранения нет статуса «Подключено»');

    // Отмена — без изменений и скролла
    const yC1 = await page.evaluate(() => window.scrollY);
    await page.locator(sel.cards).first().locator(sel.cardEdit).first().click();
    await page.waitForTimeout(300);
    const cancelBtn = page.locator(sel.cards).first().locator(sel.cardCancel).first();
    assert(await cancelBtn.count() > 0, 'нет кнопки «Отмена» в инлайн-редакторе (data-testid=card-cancel-btn)');
    const yC2 = await page.evaluate(() => window.scrollY);
    assert(Math.abs(yC2 - yC1) <= 5, 'scrollY изменился при открытии редактора (отмена-тест): ' + yC1 + ' → ' + yC2);
    await cancelBtn.click();
    await page.waitForTimeout(350);
    assert(await page.locator(sel.cards).first().locator(sel.inlineEditor).count() === 0, 'после «Отмена» редактор не свернулся');
    modelsRes = await api(page, 'GET', '/api/models?connection_id=' + encodeURIComponent(connId));
    prim = (modelsRes.json.models || []).filter(m => m.is_primary);
    assert(prim.length === 1 && prim[0].model_id === 'glm-vision-test', '«Отмена» изменила primary');
    await shot(page, 'master-cards-inline-editor-1280.png');

    // вернуть primary на zai-glm-5-3-flash для следующих сценариев
    const cardAgain = page.locator(sel.cards).first();
    await cardAgain.locator(sel.cardEdit).first().click();
    await page.waitForTimeout(300);
    await cardAgain.locator(sel.rowBy('zai-glm-5-3-flash')).locator('input[type="radio"]').first().check();
    await cardAgain.locator(sel.cardSave).first().click();
    await page.waitForTimeout(800);
    modelsRes = await api(page, 'GET', '/api/models?connection_id=' + encodeURIComponent(connId));
    prim = (modelsRes.json.models || []).filter(m => m.is_primary);
    assert(prim.length === 1 && prim[0].model_id === 'zai-glm-5-3-flash', 'возврат primary на zai не удался: ' + (prim[0] && prim[0].model_id));
    emit(id, name, 'PASS', 'редактор внутри карточки, scrollY±0, primary сменён на glm-vision-test и возвращён на zai, «Отмена» без изменений, карточек=' + cardCount1);
  } catch (e) {
    emit(id, name, 'FAIL', String(e && e.message || e));
  } finally {
    await context.close().catch(() => {});
  }
}

// ---------------------------------------------------------------------------
// S4 — инлайн-цена per-model (PATCH)
// ---------------------------------------------------------------------------
async function scenario4(browser) {
  const id = 'S4', name = 'Инлайн-цена per-model: бейдж «Цена не указана» и PATCH';
  const { context, page } = await makeContext(browser, { scenario: id });
  try {
    await gotoApp(page);
    await gotoSection(page, 'providers');
    const card = page.locator(sel.cards).first();
    if (!(await card.count())) { skipOrFail(id, name, 'нет сохранённой карточки (S1 не выполнен?)'); return; }
    const editBtn = card.locator(sel.cardEdit).first();
    if (await editBtn.count()) {
      await card.scrollIntoViewIfNeeded();
      await editBtn.click();
      await page.waitForTimeout(400);
    }
    const row = card.locator(sel.rowBy('zai-glm-5-3-flash'));
    if (!(await row.count())) { skipOrFail(id, name, 'нет строки zai-glm-5-3-flash в редакторе карточки'); return; }
    const badge = row.locator(sel.priceBadgeUnknown).first();
    if (!(await badge.count())) { skipOrFail(id, name, 'нет бейджа «Цена не указана» (.price-badge.is-unknown / data-testid=price-unknown-badge)'); return; }
    const badgeText = await badge.innerText().catch(() => '');
    assert(badgeText.includes('Цена не указана'), 'бейдж без текста «Цена не указана»: "' + badgeText.trim() + '"');
    let pin = row.locator(sel.priceInput).first();
    let pout = row.locator(sel.priceOutput).first();
    if (!(await pin.count()) || !(await pout.count())) {
      const priceInputs = row.locator('.model-row-prices input');
      if (await priceInputs.count() >= 2) {
        pin = priceInputs.nth(0);
        pout = priceInputs.nth(1);
      }
    }
    if (!(await pin.count()) || !(await pout.count())) { skipOrFail(id, name, 'нет полей цены (data-testid=price-input/price-output)'); return; }
    await pin.fill('0.3');
    await pout.fill('0.6');
    const patchP = page.waitForResponse(r => /\/api\/connections\/[^/]+\/models\//.test(r.url()) && r.request().method() === 'PATCH', { timeout: 25000 }).catch(() => null);
    const rowSave = row.locator(sel.priceSave).first();
    if (await rowSave.count()) {
      await rowSave.click();
    } else {
      const cardSave = card.locator(sel.cardSave).first();
      if (!(await cardSave.count())) { skipOrFail(id, name, 'нет кнопки сохранения цены (data-testid=price-save-btn/card-save-btn)'); return; }
      await cardSave.click();
    }
    const patchResp = await patchP;
    assert(patchResp, 'PATCH цены модели не был отправлен (нет запроса PATCH /api/connections/{id}/models/{model})');
    assert(patchResp.status() < 400, 'PATCH цены вернул ' + patchResp.status());
    await page.waitForTimeout(700);

    const conns = await api(page, 'GET', '/api/connections');
    const connId = conns.json.connections[0].id;
    const modelsRes = await api(page, 'GET', '/api/models?connection_id=' + encodeURIComponent(connId));
    const byId = {};
    for (const m of (modelsRes.json.models || [])) byId[m.model_id] = m;
    const zai = byId['zai-glm-5-3-flash'] || {};
    assert(Math.abs((zai.price_input_per_1m || 0) - 0.3) < 1e-9, 'цена input zai = ' + zai.price_input_per_1m + ', ожидалось 0.3');
    assert(Math.abs((zai.price_output_per_1m || 0) - 0.6) < 1e-9, 'цена output zai = ' + zai.price_output_per_1m + ', ожидалось 0.6');
    const vi = byId['glm-vision-test'] || {};
    assert(vi.price_input_per_1m === null && vi.price_output_per_1m === null,
      'цена glm-vision-test изменилась: ' + vi.price_input_per_1m + '/' + vi.price_output_per_1m);
    const pr = byId['priced-model-1'] || {};
    assert(pr.price_input_per_1m === 0.5 && pr.price_output_per_1m === 1.5,
      'тариф priced-model-1 изменился: ' + pr.price_input_per_1m + '/' + pr.price_output_per_1m);

    const badgeLeft = await card.locator(sel.rowBy('zai-glm-5-3-flash')).locator(sel.priceBadgeUnknown).count();
    assert(badgeLeft === 0, 'бейдж «Цена не указана» не исчез после сохранения цены');
    const cancel = card.locator(sel.cardCancel).first();
    if (await cancel.count()) {
      await cancel.click();
      await page.waitForTimeout(300);
    }
    emit(id, name, 'PASS', 'PATCH цены zai=0.3/0.6; glm-vision-test остался без цены; priced-model-1=0.5/1.5 не тронут; бейдж исчез');
  } catch (e) {
    emit(id, name, 'FAIL', String(e && e.message || e));
  } finally {
    await context.close().catch(() => {});
  }
}

// ---------------------------------------------------------------------------
// S5 — каталог провайдеров: Mistral «Подключено», настройки → инлайн-редактор
// ---------------------------------------------------------------------------
async function scenario5(browser) {
  const id = 'S5', name = 'Каталог: Mistral «Подключено» по реальному подключению';
  const { context, page } = await makeContext(browser, { scenario: id });
  try {
    await gotoApp(page);
    await gotoSection(page, 'providers');
    const catalog = page.locator(sel.providerCatalog).first();
    if (!(await catalog.count())) { skipOrFail(id, name, 'нет каталога провайдеров'); return; }
    const created = await api(page, 'POST', '/api/connections', {
      name: 'Mistral mock (W3)',
      provider: 'mistral',
      base_url: MOCK_BASE,
      default_model: 'codestral-2508',
      auth_type: 'bearer',
      api_key: KEY,
      max_retries: 0,
    });
    assert(created.status === 201, 'POST /api/connections (mistral) → ' + created.status + ' ' + JSON.stringify(created.json).slice(0, 200));
    const newId = created.json.id;
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.waitForTimeout(700);
    await gotoSection(page, 'providers');
    const pCard = page.locator(sel.providerCard('mistral')).first();
    if (!(await pCard.count())) { skipOrFail(id, name, 'нет карточки провайдера mistral (data-testid=provider-card[data-provider="mistral"])'); return; }
    const pText = await pCard.innerText();
    assert(pText.includes('Подключено'), 'карточка Mistral не показывает «Подключено»: ' + pText.replace(/\s+/g, ' ').slice(0, 200));
    const cardsBefore = await page.locator(sel.cards).count();
    const settingsBtn = pCard.locator(sel.providerSettings).first();
    if (!(await settingsBtn.count())) { skipOrFail(id, name, 'нет кнопки настроек на карточке Mistral (data-testid=provider-settings-btn)'); return; }
    await settingsBtn.click();
    await page.waitForTimeout(800);
    const cardsAfter = await page.locator(sel.cards).count();
    assert(cardsAfter === cardsBefore, 'клик настроек изменил число карточек подключений: ' + cardsBefore + ' → ' + cardsAfter);
    const editorState = await page.evaluate((cid) => {
      const cards = Array.from(document.querySelectorAll('.connection-card'));
      const same = cards.filter(c => c.getAttribute('data-connection-id') === cid);
      if (same.length > 1) return 'duplicate';
      if (same.length === 1) return same[0].querySelector('.card-inline-editor') ? 'ok' : 'no-editor';
      const withEditor = cards.filter(c => c.querySelector('.card-inline-editor'));
      return withEditor.length === 1 ? 'ok-other' : 'no-card';
    }, newId);
    assert(editorState === 'ok' || editorState === 'ok-other', 'инлайн-редактор не открылся на месте: ' + editorState);
    await shot(page, 'master-cards-catalog-mistral-1280.png');
    emit(id, name, 'PASS', 'Mistral «Подключено» по реальному ConnectionStore; настройки открыли инлайн-редактор на месте без дубликата');
  } catch (e) {
    emit(id, name, 'FAIL', String(e && e.message || e));
  } finally {
    await context.close().catch(() => {});
  }
}

// ---------------------------------------------------------------------------
// S6 — темы, FOUC, системная тема, select color-scheme, overflow 1280/380
// ---------------------------------------------------------------------------
async function scenario6(browser) {
  const id = 'S6', name = 'Темы и FOUC: dark/system/light, cookie, storage, select, overflow 1280/380';
  const { context, page } = await makeContext(browser, { scenario: id, colorScheme: 'dark' });
  try {
    await page.goto(APP + '/', { waitUntil: 'domcontentloaded', timeout: 30000 });
    const early = await page.evaluate(() => ({
      theme: document.documentElement.dataset.theme || '',
      pref: document.documentElement.dataset.themePreference || '',
      bg: getComputedStyle(document.body).backgroundColor,
    }));
    if (!early.theme) { skipOrFail(id, name, 'нет data-theme на <html> при загрузке (theme.js/инлайн-скрипт не интегрированы)'); return; }
    assert(early.theme === 'dark', 'при color_scheme=dark и чистом контексте data-theme=' + early.theme + ', ожидалось dark');
    const L0 = luminance(early.bg);
    assert(L0 !== null && L0 < 90, 'фон body на DOMContentLoaded не тёмный: ' + early.bg);
    await page.waitForLoadState('load').catch(() => {});
    await page.reload({ waitUntil: 'domcontentloaded' });
    const afterReload = await page.evaluate(() => ({
      theme: document.documentElement.dataset.theme || '',
      bg: getComputedStyle(document.body).backgroundColor,
    }));
    assert(afterReload.theme === 'dark', 'после reload тема не dark: ' + afterReload.theme);
    const L1 = luminance(afterReload.bg);
    assert(L1 !== null && L1 < 90, 'фон body после reload не тёмный: ' + afterReload.bg);

    const btn = v => page.locator(sel.themeBtn(v)).first();
    if (!(await btn('light').count()) || !(await btn('dark').count()) || !(await btn('system').count())) {
      skipOrFail(id, name, 'нет переключателя тем (.theme-switch [data-theme-value] / data-testid=theme-btn-*)');
      return;
    }
    const readState = () => page.evaluate(() => {
      const s = document.querySelector('select');
      return {
        theme: document.documentElement.dataset.theme || '',
        bg: getComputedStyle(document.body).backgroundColor,
        colorScheme: s ? getComputedStyle(s).colorScheme : '(нет select)',
      };
    });

    await btn('light').click();
    await page.waitForTimeout(300);
    let st = await readState();
    assert(st.theme === 'light', 'после «Дневная» data-theme=' + st.theme);
    let L = luminance(st.bg);
    assert(L !== null && L > 170, 'фон body после «Дневная» не светлый: ' + st.bg);
    assert(String(st.colorScheme).includes('light'), 'computed color-scheme у <select> не light: ' + st.colorScheme);
    await shot(page, 'master-themes-light-1280.png');

    await btn('dark').click();
    await page.waitForTimeout(300);
    st = await readState();
    assert(st.theme === 'dark', 'после «Ночная» data-theme=' + st.theme);
    L = luminance(st.bg);
    assert(L !== null && L < 90, 'фон body после «Ночная» не тёмный: ' + st.bg);
    assert(String(st.colorScheme).includes('dark'), 'computed color-scheme у <select> не dark: ' + st.colorScheme);
    await shot(page, 'master-themes-dark-1280.png');

    // reload сохраняет «Дневную» (cookie), storage пуст
    await btn('light').click();
    await page.waitForTimeout(300);
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.waitForTimeout(350);
    const rl = await page.evaluate(() => document.documentElement.dataset.theme || '');
    assert(rl === 'light', 'после reload тема не сохранилась как light: ' + rl);
    const cookies = await context.cookies();
    const tc = cookies.find(c => c.name === 'gepa_theme');
    assert(tc && tc.value === 'light', 'cookie gepa_theme не равен light: ' + JSON.stringify(tc && tc.value));
    const storage = await page.evaluate(() => ({ ls: localStorage.length, ss: sessionStorage.length }));
    assert(storage.ls === 0 && storage.ss === 0, 'localStorage/sessionStorage должны быть пусты: ' + JSON.stringify(storage));

    // «Как в системе»: при light → светлая, затем emulate dark без перезагрузки → тёмная ≤1с
    await page.emulateMedia({ colorScheme: 'light' });
    await btn('system').click();
    await page.waitForTimeout(350);
    let sysT = await page.evaluate(() => document.documentElement.dataset.theme || '');
    assert(sysT === 'light', '«Как в системе» при light дала тему ' + sysT);
    await page.emulateMedia({ colorScheme: 'dark' });
    let changed = false;
    for (let i = 0; i < 20; i++) {
      await page.waitForTimeout(50);
      sysT = await page.evaluate(() => document.documentElement.dataset.theme || '');
      if (sysT === 'dark') { changed = true; break; }
    }
    assert(changed, 'системная тема не сменилась на dark без перезагрузки (текущая: ' + sysT + ')');

    // overflow на 1280 и 380 по всем вкладкам
    const navs = await navNames(page);
    const overflow = [];
    for (const w of [1280, 380]) {
      await page.setViewportSize({ width: w, height: 900 });
      await page.waitForTimeout(250);
      const tabs = navs.length ? navs : [{ name: '' }];
      for (const t of tabs) {
        if (t.name) {
          const link = page.locator('[data-testid="nav-' + t.name + '"], [data-nav-link="' + t.name + '"]').first();
          if (await link.count()) {
            await link.click().catch(() => {});
            await page.waitForTimeout(300);
          }
        }
        const m = await page.evaluate(() => ({ sw: document.documentElement.scrollWidth, iw: window.innerWidth }));
        if (m.sw > m.iw + 1) overflow.push(w + 'px/' + (t.name || 'current') + ': ' + m.sw + '>' + m.iw);
      }
    }
    assert(overflow.length === 0, 'горизонтальный overflow: ' + overflow.join('; '));

    // скриншоты 380 (light/dark)
    await page.setViewportSize({ width: 380, height: 900 });
    await page.waitForTimeout(250);
    await btn('light').click();
    await page.waitForTimeout(300);
    await shot(page, 'master-themes-light-380.png');
    await btn('dark').click();
    await page.waitForTimeout(300);
    await shot(page, 'master-themes-dark-380.png');
    await page.setViewportSize({ width: 1280, height: 900 });
    emit(id, name, 'PASS', 'dark на DOMContentLoaded без FOUC; reload; кнопки light/dark; «Как в системе» live по ОС; cookie; storage=0; color-scheme select; overflow 1280/380 чисто');
  } catch (e) {
    emit(id, name, 'FAIL', String(e && e.message || e));
  } finally {
    await context.close().catch(() => {});
  }
}

// ---------------------------------------------------------------------------
// S7 — экран «Новый промпт»
// ---------------------------------------------------------------------------
async function detectStage(page) {
  return page.evaluate(() => {
    const q = document.querySelector('[data-testid="question-card"], .question-card, [data-testid="question-input"]');
    const res = document.querySelector('[data-testid="prompt-result"]');
    const errBox = Array.from(document.querySelectorAll('.error-box, [role="alert"], [data-testid="error-box"]'))
      .find(e => e.offsetParent !== null && (e.textContent || '').trim().length > 0);
    return {
      questions: !!q,
      result: !!res,
      error: errBox ? (errBox.textContent || '').trim().slice(0, 200) : '',
    };
  });
}

async function waitStage(page, want, timeoutMs) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const s = await detectStage(page);
    if (want.includes('result') && s.result) return s;
    if (want.includes('questions') && s.questions) return s;
    if (s.error && !s.questions && !s.result) return s;
    await page.waitForTimeout(200);
  }
  return detectStage(page);
}

async function answerQuestions(page, answerText) {
  const cards = page.locator(sel.questionCard);
  const n = await cards.count();
  let filled = 0;
  if (n === 0) {
    const inputs = page.locator('[data-testid="question-input"], [data-question-id] input, [data-question-id] textarea');
    const m = await inputs.count();
    for (let i = 0; i < m; i++) {
      const el = inputs.nth(i);
      if (await el.isVisible().catch(() => false)) {
        await el.fill(answerText).catch(() => {});
        filled++;
      }
    }
    return filled;
  }
  for (let i = 0; i < n; i++) {
    const card = cards.nth(i);
    const ta = card.locator('textarea, input[type="text"], input:not([type])').first();
    const selEl = card.locator('select').first();
    const radio = card.locator('input[type="radio"]').first();
    if (await ta.count() && await ta.isVisible().catch(() => false)) {
      await ta.fill(answerText);
      filled++;
    } else if (await selEl.count()) {
      const opts = await selEl.locator('option').evaluateAll(os => os.map(o => o.value).filter(v => v));
      if (opts.length) { await selEl.selectOption(opts[0]); filled++; }
    } else if (await radio.count()) {
      await radio.check().catch(() => {});
      filled++;
    }
  }
  return filled;
}

async function scenario7(browser) {
  const id = 'S7', name = 'Экран «Новый промпт»: сырьё → модель → готовый промпт без анкеты';
  try {
    const passes = [
      { theme: 'light', width: 1280, primary: true },
      { theme: 'light', width: 380, primary: false },
      { theme: 'dark', width: 1280, primary: false },
      { theme: 'dark', width: 380, primary: false },
    ];
    const notes = [];
    let sawAny = false;
    for (const pass of passes) {
      const { context, page } = await makeContext(browser, {
        scenario: id,
        width: pass.width,
        colorScheme: pass.theme === 'dark' ? 'dark' : 'light',
        cookies: [{ name: 'gepa_theme', value: pass.theme, url: APP }],
      });
      try {
        await context.grantPermissions(['clipboard-read', 'clipboard-write'], { origin: APP }).catch(() => {});
        await gotoApp(page);
        await gotoSection(page, 'new');
        const req = page.locator(sel.requestText).first();
        if (!(await req.count())) { skipOrFail(id, name, 'нет поля запроса (data-testid=request-text)'); return; }
        sawAny = true;
        const formState = await req.evaluate(e => ({ value: e.value, placeholder: e.getAttribute('placeholder') || '' }));
        const adv = await page.evaluate(() => {
          const ak = document.querySelector('[data-testid="analysis-kind"], #analysis-kind');
          if (!ak) return { ok: null };
          const det = ak.closest('details');
          const visible = ak.offsetParent !== null && (!det || det.open);
          return { ok: !visible, inDetails: !!det };
        });
        if (pass.primary) {
          assert(formState.value === '', 'поле запроса должно быть пустым, value=' + JSON.stringify(formState.value));
          assert(formState.placeholder.trim().length > 20, 'в placeholder нет примера запроса');
          if (adv.ok === false) {
            if (!adv.inDetails) { skipOrFail(id, name, 'поле «Вид анализа» не в свёрнутом «Дополнительно»'); return; }
            throw new Error('«Вид анализа» виден на экране, должен быть скрыт в свёрнутом «Дополнительно»');
          }
          if (adv.ok === null) { skipOrFail(id, name, 'нет свёрнутого блока «Дополнительно» с полем «Вид анализа»'); return; }
          const modelSel = page.locator('[data-testid="prompt-model-select"], #prompt-gen-model').first();
          assert(await modelSel.count() && await modelSel.isVisible(), 'селектор модели не виден на экране «Новый промпт»');
          const genBtn = page.locator('[data-testid="generate-ai-btn"], #btn-submit-task').first();
          assert(await genBtn.count() && await genBtn.isVisible(), 'главная кнопка «Создать промпт» не видна');
          const chip = page.locator('[data-testid="example-chip"], #examples-list button').first();
          assert(!(await chip.count()) || !(await chip.isVisible()), 'чипсы примеров должны быть удалены с экрана «Новый промпт»');
        }
        await shot(page, 'master-prompt-empty-' + pass.theme + '-' + pass.width + '.png');

        await req.fill(REQUEST_TEXT);
        const analyze = page.locator(sel.analyzeBtn).first();
        if (!(await analyze.count())) { skipOrFail(id, name, 'нет кнопки создания промпта'); return; }
        const taskP = page.waitForResponse(r => {
          try { return new URL(r.url()).pathname === '/api/tasks' && r.request().method() === 'POST'; } catch (e) { return false; }
        }, { timeout: 20000 }).catch(() => null);
        await analyze.click();
        const taskResp = await taskP;
        let taskId = null;
        if (taskResp) { try { taskId = (await taskResp.json()).task_id || null; } catch (e) { taskId = null; } }

        let stage = { questions: false, result: false, error: '' };
        const stageDeadline = Date.now() + 45000;
        while (Date.now() < stageDeadline) {
          const bc = page.locator(sel.budgetConfirm).first();
          if (await bc.count() && await bc.isVisible().catch(() => false)) {
            await bc.click().catch(() => {});
            await page.waitForTimeout(250);
          }
          stage = await detectStage(page);
          if (stage.result) break;
          if (stage.error && !stage.questions && !stage.result) throw new Error('ошибка на экране: ' + stage.error);
          await page.waitForTimeout(250);
        }
        if (!stage.result) throw new Error('готовый промпт не появился на этом же экране: ' + JSON.stringify(stage));
        assert(!stage.questions, 'показана анкета/вопросы — модель должна работать без обязательных вопросов');

        const bodyText = await page.locator('body').innerText();
        assert(!/следующий\s+подэтап/i.test(bodyText), 'на странице есть текст «следующий подэтап»');
        assert(!/Вопрос\s+1\s+из/i.test(bodyText), 'на странице показана анкета «Вопрос 1 из …»');
        const resCard = page.locator(sel.promptResult).first();
        const resText = await resCard.innerText();
        assert(resText.includes('Промпт готов'), 'в карточке результата нет заголовка «Промпт готов»: ' + resText.replace(/\s+/g, ' ').slice(0, 140));
        const outEl = page.locator(sel.promptOutput).first();
        assert(await outEl.count() > 0, 'нет текста промпта (data-testid=prompt-output)');
        const promptText = (await outEl.innerText()).trim();
        assert(promptText.length >= 40, 'текст промпта слишком короткий (' + promptText.length + ' симв.)');
        assert(!resText.includes('Сгенерирован шаблонным генератором'), 'показан шаблонный генератор вместо ИИ');
        if (pass.primary) {
          const t = resText.toLowerCase();
          assert(t.includes('модель') || t.includes('ии') || t.includes('priced-model-1') || t.includes('zai-glm'),
            'в карточке результата не видно источника «модель/ИИ»');
          const versionsCount = await page.locator('[data-testid="prompt-version"]').count();
          assert(versionsCount >= 1, 'список версий промпта пуст');
        }

        const hashBox = await page.evaluate(() => {
          const els = Array.from(document.querySelectorAll('[class*="success"], .notice, .info-box, [role="status"]'));
          return els.some(e => {
            if (e.offsetParent === null) return false;
            const t = (e.textContent || '').trim();
            return /^[0-9a-f]{8,64}$/i.test(t);
          });
        });
        assert(!hashBox, 'найден зелёный/статусный блок с одним хэшем');

        const hashProminent = await page.evaluate((tid) => {
          if (!tid) return { prominent: false };
          const el = document.querySelector('[data-testid="task-hash"]');
          if (el && el.offsetParent !== null && !el.closest('details:not([open])')) return { prominent: true, where: 'task-hash' };
          const needle = String(tid).slice(0, 12);
          const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
          let node;
          while ((node = walker.nextNode())) {
            const t = (node.nodeValue || '').trim();
            if (!t || !t.includes(needle)) continue;
            const pe = node.parentElement;
            if (!pe || pe.offsetParent === null) continue;
            if (pe.closest('details:not([open]), [hidden]')) continue;
            return { prominent: true, where: 'text' };
          }
          return { prominent: false };
        }, taskId);
        assert(!hashProminent.prominent, 'ID/хэш задачи показан на главном месте (' + hashProminent.where + ')');

        await shot(page, 'master-prompt-ready-' + pass.theme + '-' + pass.width + '.png');
        notes.push(pass.theme + '/' + pass.width + ': модель, без анкеты');

        if (pass.primary) {
          const copyBtn = page.locator(sel.promptCopy).first();
          assert(await copyBtn.count() > 0, 'нет кнопки «Скопировать» (data-testid=prompt-copy-btn)');
          await copyBtn.click();
          await page.waitForTimeout(450);
          const copyState = await page.evaluate(() => {
            const b = document.querySelector('[data-testid="prompt-copy-btn"]');
            const noteEls = Array.from(document.querySelectorAll('[data-testid="copy-feedback"], .copy-feedback, [role="status"], .inline-status'));
            return {
              btn: b ? (b.textContent || '') : '',
              note: noteEls.map(e => (e.textContent || '').trim()).join(' | '),
            };
          });
          let clip = null;
          try { clip = await page.evaluate(() => navigator.clipboard.readText()); } catch (e) { clip = null; }
          const copiedFlag = /Скопировано/i.test(copyState.btn) || /Скопировано/i.test(copyState.note);
          assert(copiedFlag || (clip && clip.trim().length > 0), 'после «Скопировать» нет состояния «Скопировано» и буфер пуст');
          if (clip && clip.trim()) {
            const clipNorm = String(clip).replace(/\r\n/g, '\n').replace(/\r/g, '\n');
            const promptNorm = String(promptText).replace(/\r\n/g, '\n').replace(/\r/g, '\n');
            const head = promptNorm.trim().slice(0, 30);
            assert(clipNorm.includes(head) || clipNorm.trim().slice(0, 30) === head, 'в буфере обмена не текст промпта');
          }

          const improveBtn = page.locator(sel.promptImprove).first();
          assert(await improveBtn.count() > 0, 'нет кнопки «Улучшить» (data-testid=prompt-improve-btn)');
          const versionsBefore = await page.locator(sel.promptVersions).count();
          await improveBtn.click();
          await page.waitForTimeout(700);
          const bc = page.locator(sel.budgetConfirm).first();
          if (await bc.count() && await bc.isVisible().catch(() => false)) await bc.click().catch(() => {});
          let improved = false;
          let versionsAfter = versionsBefore;
          const deadline = Date.now() + 90000;
          while (Date.now() < deadline) {
            await page.waitForTimeout(500);
            const bc2 = page.locator(sel.budgetConfirm).first();
            if (await bc2.count() && await bc2.isVisible().catch(() => false)) await bc2.click().catch(() => {});
            versionsAfter = await page.locator(sel.promptVersions).count();
            const outNow = await page.locator(sel.promptOutput).first().innerText().catch(() => '');
            if (versionsAfter > versionsBefore || (outNow && outNow !== promptText)) { improved = true; break; }
          }
          assert(improved, '«Улучшить» не дало новую версию/новый текст (версий ' + versionsBefore + ' → ' + versionsAfter + ')');
          const vbox = page.locator(sel.promptVersionsBox).first();
          const vboxText = (await vbox.count()) ? (await vbox.innerText().catch(() => '')) : '';
          assert(versionsAfter >= 2 || vboxText.length > 0, 'предыдущая версия недоступна в списке версий');

          const saveBtn = page.locator(sel.promptSave).first();
          assert(await saveBtn.count() > 0, 'нет кнопки «Сохранить» (data-testid=prompt-save-btn)');
          await saveBtn.click();
          await page.waitForTimeout(700);
          const savedState = await page.evaluate(() => {
            const els = Array.from(document.querySelectorAll('[data-testid="prompt-save-btn"], [data-testid="prompt-saved"], [role="status"], .inline-status'));
            return els.map(e => (e.textContent || '').trim()).join(' | ');
          });
          assert(/Сохранено/i.test(savedState), 'после «Сохранить» нет состояния «Сохранено»: ' + savedState.slice(0, 200));
        }
      } finally {
        await context.close().catch(() => {});
      }
    }
    if (!sawAny) { return; }
    emit(id, name, 'PASS', 'пустая форма с placeholder; «Дополнительно» свёрнуто; модель выбрана видимо; один клик → готовый промпт на этом же экране без анкеты; копия/улучшение/сохранение; 12 скриншотов');
  } catch (e) {
    emit(id, name, 'FAIL', String(e && e.message || e));
  }
}

// ---------------------------------------------------------------------------
// S8 — глобально: утечка ключа, ошибки консоли
// ---------------------------------------------------------------------------
async function scenario8(browser) {
  const id = 'S8', name = 'Глобально: ключа нет в HTML/storage, uncaught pageerror = 0';
  const { context, page } = await makeContext(browser, { scenario: id });
  try {
    await gotoApp(page);
    await gotoSection(page, 'providers');
    const base = page.locator(sel.baseUrl).first();
    const keyInput = page.locator(sel.apiKey).first();
    if (!(await base.count()) || !(await keyInput.count())) { skipOrFail(id, name, 'нет формы подключения для ввода ключа'); return; }
    await base.fill(MOCK_BASE);
    await keyInput.fill(KEY);
    await page.waitForTimeout(350);
    const leak1 = await page.evaluate((k) => ({
      html: document.documentElement.outerHTML.includes(k),
      ls: localStorage.length,
      ss: sessionStorage.length,
    }), KEY);
    assert(!leak1.html, 'ключ виден в HTML после ввода в поле');
    assert(leak1.ls === 0 && leak1.ss === 0, 'localStorage/sessionStorage не пусты: ' + JSON.stringify(leak1));
    await keyInput.fill('');
    await base.fill('');
    await page.waitForTimeout(350);
    const leak2 = await page.evaluate((k) => document.documentElement.outerHTML.includes(k), KEY);
    assert(!leak2, 'ключ остался в HTML после очистки формы');
    const pe = pageErrors.slice();
    assert(pe.length === 0, 'uncaught pageerror: ' + pe.map(p => p.scenario + ': ' + p.message).join(' | ').slice(0, 500));
    emit(id, name, 'PASS', 'ключа нет в HTML и storage; pageerror=0; фоновых 401: ' + background401.length + '; console.error: ' + consoleErrors.length);
  } catch (e) {
    emit(id, name, 'FAIL', String(e && e.message || e));
  } finally {
    await context.close().catch(() => {});
  }
}

async function main() {
  const launched = await launch();
  if (launched.error) {
    for (const [id, name] of [['S2', 'Ручной Model ID'], ['S1', 'Подключение'], ['S3', 'Инлайн-редактор'], ['S4', 'Цена per-model'], ['S5', 'Каталог провайдеров'], ['S6', 'Темы/FOUC'], ['S7', 'Новый промпт'], ['S8', 'Ключ/консоль']]) {
      if (only(id)) skipOrFail(id, name, launched.error);
    }
    process.exit(0);
    return;
  }
  const browser = launched.browser;
  console.error('[ui] browser channel: ' + launched.channel);
  try {
    if (only('S2')) await scenario2(browser);
    if (only('S1')) await scenario1(browser);
    if (only('S3')) await scenario3(browser);
    if (only('S4')) await scenario4(browser);
    if (only('S5')) await scenario5(browser);
    if (only('S6')) await scenario6(browser);
    if (only('S7')) await scenario7(browser);
    if (only('S8')) await scenario8(browser);
  } finally {
    await browser.close().catch(() => {});
  }
  process.exit(0);
}

main().catch(err => {
  console.error('[ui] runner crashed: ' + String(err && err.stack || err));
  process.exit(2);
});
"""


# ---------------------------------------------------------------------------
# Запуск UI-раннера
# ---------------------------------------------------------------------------

def find_node_path() -> tuple[Optional[str], str]:
    """Найти node и NODE_PATH с playwright. Возвращает (node, node_path)."""
    node = shutil.which("node")
    candidates: list[str] = []
    env_path = os.environ.get("NODE_PATH") or ""
    for chunk in env_path.split(os.pathsep):
        if chunk.strip():
            candidates.append(chunk.strip())
    candidates.extend([
        "D:/npm-global/node_modules",
        r"D:\npm-global\node_modules",
        "C:/Users/Public/npm/node_modules",
    ])
    for cand in candidates:
        try:
            if (Path(cand) / "playwright" / "package.json").is_file():
                return node, cand
        except OSError:
            continue
    return node, env_path or ""


def node_playwright_available(node: Optional[str], node_path: str) -> tuple[bool, str]:
    if not node:
        return False, "node не найден в PATH"
    env = os.environ.copy()
    if node_path:
        env["NODE_PATH"] = node_path
    try:
        proc = subprocess.run(
            [node, "-e", "require('playwright'); console.log('ok')"],
            env=env, capture_output=True, text=True, timeout=20,
        )
    except Exception as exc:  # noqa: BLE001
        return False, f"node -e require('playwright') не выполнился: {exc}"
    if proc.returncode == 0 and "ok" in (proc.stdout or ""):
        return True, "playwright доступен"
    return False, f"node playwright не найден (NODE_PATH={node_path or '—'}): {(proc.stderr or '').strip()[:200]}"


def run_ui(args: argparse.Namespace, app_url: str, mock_base: str, tmp_dir: Path) -> None:
    node, node_path = find_node_path()
    ok, reason = node_playwright_available(node, node_path)
    if not ok:
        if args.strict_ui:
            record("UI", "Playwright E2E", "FAIL", reason)
        else:
            record("UI", "Playwright E2E", "SKIP", reason)
        return

    runner_path = tmp_dir / "ui_runner.js"
    runner_path.write_text(NODE_RUNNER, encoding="utf-8")
    cfg = {
        "appUrl": app_url,
        "mockBaseUrl": mock_base,
        "testKey": TEST_KEY,
        "screenshotsDir": str(args.screenshots_dir),
        "strictUi": bool(args.strict_ui),
        "headed": bool(args.headed),
        "only": [s.strip() for s in (args.only or "").split(",") if s.strip()],
    }
    env = os.environ.copy()
    env["NODE_PATH"] = node_path
    env["MOCK_E2E_CFG"] = json.dumps(cfg, ensure_ascii=False)
    env["PYTHONIOENCODING"] = "utf-8"
    try:
        proc = subprocess.run(
            [node, str(runner_path)],
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=float(args.ui_timeout),
            cwd=str(ROOT),
        )
    except subprocess.TimeoutExpired:
        record("UI", "Playwright E2E", "FAIL", f"UI-раннер не завершился за {args.ui_timeout}s")
        return
    except Exception as exc:  # noqa: BLE001
        record("UI", "Playwright E2E", "FAIL", f"не удалось запустить node-раннер: {exc}")
        return

    parsed = 0
    for line in (proc.stdout or "").splitlines():
        if not line.startswith("SCENARIO|"):
            if line.strip():
                print(f"[ui] {line}", flush=True)
            continue
        parts = line.split("|", 4)
        if len(parts) < 5:
            continue
        _, sid, sname, sstatus, smsg = parts
        record(sid, sname, sstatus, smsg)
        parsed += 1
    for line in (proc.stderr or "").splitlines():
        if line.strip():
            print(f"[ui:err] {line}", flush=True)
    if parsed == 0:
        record(
            "UI", "Playwright E2E", "FAIL",
            f"раннер не выдал результатов (код {proc.returncode}): "
            + ((proc.stderr or proc.stdout or "").strip()[-300:] or "нет вывода"),
        )


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Master UX E2E: mock OpenAI + GEPA Studio + Playwright.",
    )
    parser.add_argument("--no-ui", action="store_true", help="только smoke (без браузера)")
    parser.add_argument("--strict-ui", action="store_true",
                        help="отсутствие новых селекторов/тем = FAIL (после интеграции UI)")
    parser.add_argument("--only", default="",
                        help="список UI-сценариев через запятую (например S1,S3)")
    parser.add_argument("--headed", action="store_true", help="показывать окно браузера")
    parser.add_argument("--keep-tmp", action="store_true", help="не удалять временный каталог")
    parser.add_argument("--screenshots-dir", default=str(DEFAULT_SCREENSHOTS),
                        help="куда сохранять скриншоты (по умолчанию docs/assets/screenshots)")
    parser.add_argument("--ui-timeout", type=int, default=600,
                        help="таймаут UI-раннера, сек (по умолчанию 600)")
    parser.add_argument("--mock-delay-ms", type=int, default=150,
                        help="задержка mock /chat/completions в мс")
    parser.add_argument("--dump-node-script", default="",
                        help="служебно: сохранить встроенный node-раннер в файл и выйти")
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

    if args.dump_node_script:
        out = Path(args.dump_node_script)
        out.write_text(NODE_RUNNER, encoding="utf-8")
        print(f"node-раннер сохранён: {out}")
        return 0

    if not MOCK_SCRIPT.is_file():
        print(f"Ошибка: не найден {MOCK_SCRIPT}", file=sys.stderr)
        return 2

    TEST_TMP.mkdir(parents=True, exist_ok=True)
    run_root = TEST_TMP / ("master_ux_" + uuid.uuid4().hex[:8])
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
        record("SETUP-1", "mock-сервер запущен", "PASS", mock_url)

        # --- GEPA Studio ---
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        env.pop("GEPA_STUDIO_AUTH_USER", None)
        env.pop("GEPA_STUDIO_AUTH_PASSWORD_HASH", None)
        env.pop("GEPA_STUDIO_SESSION_SECRET", None)
        env.pop("GEPA_STUDIO_ENABLE_LIVE", None)
        env.pop("GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY", None)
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

        # --- smoke ---
        print("=== Smoke ===", flush=True)
        run_smoke(mock_url, mock_base, app_url)

        # --- UI ---
        print("=== UI (Playwright) ===", flush=True)
        if args.no_ui:
            record("UI", "Playwright E2E", "SKIP", "запуск с --no-ui")
        else:
            run_ui(args, app_url, mock_base, run_root)
    except KeyboardInterrupt:
        record("RUN", "Прерывание", "FAIL", "остановлено пользователем (Ctrl+C)")
    finally:
        terminate(studio_proc)
        terminate(mock_proc)
        # после TerminateProcess порты отпускаются не мгновенно — даём до 3с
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
            shutil.rmtree(run_root, ignore_errors=True)
        else:
            print(f"[tmp] сохранено: {run_root}", flush=True)

    # --- Итог ---
    passed = sum(1 for r in RECORDS if r["status"] == "PASS")
    failed = [r for r in RECORDS if r["status"] == "FAIL"]
    skipped = [r for r in RECORDS if r["status"] == "SKIP"]
    print("\n=== ИТОГ ===", flush=True)
    print(
        f"PASS: {passed} | FAIL: {len(failed)} | SKIP: {len(skipped)}",
        flush=True,
    )
    for r in failed:
        print(f"  FAIL {r['id']} {r['name']} — {r['message']}", flush=True)
    for r in skipped:
        print(f"  SKIP {r['id']} {r['name']} — {r['message']}", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
