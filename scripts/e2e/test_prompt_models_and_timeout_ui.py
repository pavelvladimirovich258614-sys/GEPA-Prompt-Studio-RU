#!/usr/bin/env python
"""E2E: модели «Нового промпта», карточка цены без автогенерации, чистое
состояние ошибки с повтором и скриншоты (локальный mock, без сети).

Сценарии
--------
MODELS-ALL-CHAT-IN-SELECT:
  * «Новый промпт» открыт; в ``#prompt-gen-model`` есть ``zai-glm-5-3-flash``
    (primary и выбран по умолчанию), ``deepseek-v4-1-flash-1017``,
    ``mistral-5-flash``, ``mistral-5-nano`` и ``codestral-2508`` (модель
    реестра из подключения); нет нечатовых ``mistral-embed`` и
    ``mistral-ocr-4`` (их отдаёт фикстура mock, но фильтр чатовых моделей их
    отсекает);
  * кнопка «Обновить список» видима, обводка ``borderTopWidth >= 1px`` и
    ``borderTopStyle == 'solid'``;
  * выбор ``deepseek-v4-1-flash-1017`` → клик «Обновить список» → выбор
    сохранился, а в тексте опции есть пометка «цена не указана»/«цена не
    задана» (факт из DOM).

MODELS-SELECT-PRICE-NO-AUTOGEN:
  * выбор модели без цены ``mistral-5-flash`` в селекторе сам показывает
    ``[data-testid="price-required-card"]`` (без нажатия «Создать промпт»);
  * карточка в режиме А (кнопка ``save-prompt-model-price`` «Сохранить цену»);
  * цены 0.2 / 0.5 → сохранение → карточка ушла, выбранной осталась
    ``mistral-5-flash``, мета ``[data-testid="prompt-model-meta"]`` содержит
    0.2 и 0.5, ``chat_calls`` у mock НЕ вырос (генерация не запускалась);
  * через API: ``GET /api/models?connection_id=...`` содержит
    ``mistral-5-flash`` с ценами 0.2/0.5 и ``is_primary == false``; цена
    подключения (``GET /api/connections``) не изменилась.

GEN-ERROR-CLEAN-STATE-AND-RETRY:
  * primary ``zai-glm-5-3-flash`` с ЗАЯВЛЕННОЙ ценой (в стенде 0.1/0.2),
    ``max_retries=0`` у подключения — иначе десять «повторов» адаптера съели
    бы одноразовый сбой mock;
  * сырьё с маркером ``PROMPT_FAIL_ONCE_500`` → «Создать промпт» → план
    подтверждения (``confirm-paid-btn``) → mock отвечает 500 →
    ``[data-testid="prompt-error-card"]``;
  * внутри карточки есть ``[data-testid="retry-prompt-generate"]``; нет
    видимых ``.budget-confirm``/``[data-testid="budget-confirm"]``; в
    ``document.body.innerText`` нет «Отправляем запрос к модели»;
  * клик «Повторить» → (если снова план — подтверждение) → промпт пришёл
    (``[data-testid="prompt-result"]``), ``#versions-list`` содержит версию
    №1; новых POST ``/api/tasks`` НЕ добавилось (повтор идёт в той же
    задаче); в ``calls_log`` mock нет признаков ACE/improve («улучши»,
    «текущий промпт:», «пожелание пользователя к улучшению»,
    ``MOCK_ACE_IMPROVED``/``MOCK_LLM_IMPROVED_V2``), а первая запись (ответ
    500) содержит текст запроса с маркером.

MODELS-UI-CLEAN-SCREENSHOTS:
  * ``pageerror`` = 0; в ``page.content()`` нет ``safeDomId``/``is not defined``;
    ``localStorage.length === 0`` и ``sessionStorage.length === 0``;
  * скриншоты ``docs/assets/screenshots/prompt-models-select-1280-dark.png``,
    ``prompt-models-price-card-1280-light.png``,
    ``prompt-models-error-1280-dark.png``,
    ``prompt-models-mobile-380-dark.png``;
  * 1280 тёмная/светлая и 380 тёмная: нет горизонтального скролла;
  * на 380px ``?``-тултип рядом с «Обновить список» в той же строке, что и
    кнопка (не одинокой строкой).

Запуск::

    ./.venv/Scripts/python.exe scripts/e2e/test_prompt_models_and_timeout_ui.py --strict-ui
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ai_ux as base  # noqa: E402

MOCK_SCRIPT = Path(__file__).resolve().parent / "mock_openai.py"
SCREENSHOTS = ROOT / "docs" / "assets" / "screenshots"
SCENARIO = "models-price-timeout"

FAIL_MARKER = "PROMPT_FAIL_ONCE_500"
TASK_TEXT = (
    FAIL_MARKER
    + " — краткая задача: напиши промпт, который вежливо отвечает гостям кофейни "
    "на вопросы о меню и не выдумывает цены"
)

MODEL_PRIMARY = "zai-glm-5-3-flash"
MODEL_DEEPSEEK = "deepseek-v4-1-flash-1017"
MODEL_PRICE_TO_SET = "mistral-5-flash"
MODEL_REGISTRY_EXISTING = "codestral-2508"
REQUIRED_IN_SELECT = (
    MODEL_PRIMARY,
    MODEL_DEEPSEEK,
    MODEL_PRICE_TO_SET,
    "mistral-5-nano",
    MODEL_REGISTRY_EXISTING,
)
FORBIDDEN_IN_SELECT = ("mistral-embed", "mistral-ocr-4")

#: Режим А (модель выбрана без pending) — кнопка «Сохранить цену»; на всякий
#: случай поддерживаем и общий устойчивый набор селекторов из контракта.
PRICE_SAVE_BTN = (
    '[data-testid="save-prompt-model-price"], '
    '[data-testid="save-price-and-run"], '
    ".price-required-card button.btn-primary"
)

#: Признаки ACE/improve в сообщениях, которые НЕ должны попасть в mock
#: при обычной генерации промпта (черновик + самокритика).
_IMPROVE_FORBIDDEN = (
    "улучшение по принципу ace",
    "улучши",
    "текущий промпт:",
    "предыдущий промпт:",
    "базовый промпт:",
    "пожелание пользователя к улучшению",
    "mock_ace_improved",
    "mock_llm_improved_v2",
)

PASSES = 0
FAILS = 0
SKIPS = 0
STRICT = False
PROBLEMS: list[str] = []

#: Счётчики запросов браузера (наполняются из page.on("request")).
TASKS_POSTS: list[str] = []
PROMPT_TASK_IDS: list[str] = []


def ok(condition: bool, message: str) -> None:
    global PASSES, FAILS
    if condition:
        PASSES += 1
        print("[PASS] " + message, flush=True)
    else:
        FAILS += 1
        PROBLEMS.append(message)
        print("[FAIL] " + message, flush=True)


def skip(message: str) -> None:
    global SKIPS
    SKIPS += 1
    print("[SKIP] " + message, flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def mock_stats_full(mock_url: str) -> dict:
    st, body = base.http_json(mock_url + "/__mock/stats", timeout=10)
    if st != 200 or not isinstance(body, dict):
        return {"chat_calls": 0, "calls_log": [], "last_user_messages": []}
    return body


def mock_reset(mock_url: str) -> None:
    base.http_json(mock_url + "/__mock/reset", method="POST", payload={}, timeout=10)


def attach_listeners(page) -> None:
    """Считать POST /api/tasks и task_id из POST /api/tasks/{id}/prompt."""

    def _on_request(req) -> None:  # noqa: ANN001
        try:
            if req.method != "POST":
                return
            url = str(req.url).split("?", 1)[0].rstrip("/")
            if url.endswith("/api/tasks"):
                TASKS_POSTS.append(url)
            elif "/api/tasks/" in url and url.endswith("/prompt"):
                mid = url.split("/api/tasks/", 1)[1].rsplit("/prompt", 1)[0]
                PROMPT_TASK_IDS.append(mid)
        except Exception:
            pass

    page.on("request", _on_request)


def connection_payload(mock_base: str, *, name: str, api_key: str) -> dict:
    return {
        "name": name,
        "base_url": mock_base,
        "provider": "custom",
        "auth_type": "bearer",
        "default_model": MODEL_PRIMARY,
        "primary_model_id": MODEL_PRIMARY,
        "api_key": api_key,
        # 0 повторов: одноразовый сбой mock (500) обязан дойти до UI, а не
        # быть «съеденным» tenacity-повтором адаптера.
        "max_retries": 0,
        "timeout_seconds": 30,
        "models": [
            {
                # primary с ЗАЯВЛЕННОЙ ценой: генерация не показывает
                # карточку цены, но требует подтверждения плана.
                "model_id": MODEL_PRIMARY,
                "context_window": 1048576,
                "price_input_per_1m": 0.1,
                "price_output_per_1m": 0.2,
                "capabilities": ["text"],
                "metadata": {},
            },
            {
                # Существующая модель реестра без цены — проверяем, что она
                # есть в селекторе (объединение реестра и /v1/models).
                "model_id": MODEL_REGISTRY_EXISTING,
                "context_window": 256000,
                "price_input_per_1m": None,
                "price_output_per_1m": None,
                "capabilities": ["text"],
                "metadata": {},
            },
        ],
    }


def select_state(page) -> dict:
    """Опции и текущий выбор нативного селектора #prompt-gen-model."""
    return page.evaluate(
        """() => {
          const sel = document.querySelector('#prompt-gen-model');
          if (!sel) return {missing: true, options: [], selected: null};
          const options = Array.from(sel.options || []).map(o => ({
            value: o.value || '',
            text: (o.textContent || '').trim(),
          }));
          const cur = sel.options && sel.selectedIndex >= 0 ? sel.options[sel.selectedIndex] : null;
          return {
            missing: false,
            disabled: !!sel.disabled,
            options,
            selected: cur ? {value: cur.value || '', text: (cur.textContent || '').trim()} : null,
          };
        }"""
    )


def option_for(state: dict, model_id: str) -> dict | None:
    for opt in state.get("options") or []:
        if model_id in (opt.get("value") or "") or model_id in (opt.get("text") or ""):
            return opt
    return None


def ensure_new_prompt_open(page) -> bool:
    for selector in ('#section-new', '#new-prompt-card'):
        loc = page.locator(selector).first
        try:
            if loc.count() and loc.is_visible():
                return True
        except Exception:
            continue
    if base.tab_nav(page, "new"):
        return True
    page.locator('[data-testid="nav-new"]').first.click()
    page.wait_for_timeout(350)
    return bool(page.locator("#section-new").first.is_visible())


def wait_choices_ready(page, timeout: float = 25.0) -> dict:
    """Дождаться, пока селектор моделей наполнится (не заглушка загрузки)."""
    deadline = time.time() + timeout
    state = select_state(page)
    while time.time() < deadline:
        state = select_state(page)
        options = state.get("options") or []
        usable = [opt for opt in options if opt.get("value")]
        if not state.get("missing") and len(usable) >= 2 and any(
            MODEL_PRIMARY in (opt.get("text") or "") or MODEL_PRIMARY in (opt.get("value") or "")
            for opt in usable
        ):
            return state
        page.wait_for_timeout(200)
    return state


def refresh_status_text(page) -> str:
    loc = page.locator("#prompt-model-refresh-status").first
    try:
        if loc.count() == 0:
            return ""
        return str(loc.inner_text() or "").strip()
    except Exception:
        return ""


def confirm_or_error(page, total_timeout: float = 45.0) -> dict:
    """Честно подтвердить план (если показан) и дождаться карточки ошибки."""
    deadline = time.time() + total_timeout
    confirmed = 0
    while time.time() < deadline:
        err = base.locator_first(page, ['[data-testid="prompt-error-card"]'], visible=True)
        if err is not None:
            return {"confirmed": confirmed, "error": err}
        btn = base.locator_first(page, ['[data-testid="confirm-paid-btn"]'], visible=True)
        if btn is not None:
            try:
                btn.click()
                confirmed += 1
            except Exception:
                pass
            page.wait_for_timeout(300)
            continue
        page.wait_for_timeout(150)
    return {"confirmed": confirmed, "error": None}


def confirm_until_prompt(page, total_timeout: float = 45.0) -> int:
    """Подтверждать план, пока не появится результат промпта. Вернуть число кликов."""
    deadline = time.time() + total_timeout
    confirmed = 0
    while time.time() < deadline:
        if base.locator_first(page, ['[data-testid="prompt-result"]'], visible=True) is not None:
            return confirmed
        btn = base.locator_first(page, ['[data-testid="confirm-paid-btn"]'], visible=True)
        if btn is not None:
            try:
                btn.click()
                confirmed += 1
            except Exception:
                pass
            page.wait_for_timeout(300)
            continue
        page.wait_for_timeout(150)
    return confirmed


def refresh_button_locator(page):
    return base.wait_any(page, ['[data-testid="refresh-prompt-models"]'], timeout_ms=8000, visible=True)


def do_refresh_models(page) -> tuple[bool, str]:
    """Клик «Обновить список» и ожидание завершения (кнопка снова активна)."""
    btn = refresh_button_locator(page)
    if btn is None:
        return False, "кнопка «Обновить список» не найдена"
    btn.click()
    deadline = time.time() + 25.0
    status = ""
    while time.time() < deadline:
        status = refresh_status_text(page)
        try:
            disabled = btn.is_disabled()
        except Exception:
            disabled = False
        if status and not disabled and "Обновляем" not in status:
            page.wait_for_timeout(200)
            return True, status
        page.wait_for_timeout(150)
    return False, "обновление не завершилось: status=" + status[:120]


def save_price_card(page, price_in: str, price_out: str) -> dict:
    """Заполнить карточку цены и нажать кнопку сохранения."""
    card = base.wait_any(page, ['[data-testid="price-required-card"]'], timeout_ms=8000, visible=True)
    if card is None:
        return {"ok": False, "reason": "price-required-card не появилась"}
    in_loc = card.locator('[data-testid="price-input-in"]').first
    out_loc = card.locator('[data-testid="price-input-out"]').first
    if in_loc.count() == 0 or out_loc.count() == 0:
        return {"ok": False, "reason": "нет полей price-input-in/price-input-out"}
    in_loc.fill(price_in)
    out_loc.fill(price_out)
    page.wait_for_timeout(200)
    btn = card.locator(PRICE_SAVE_BTN).first
    if btn.count() == 0:
        return {"ok": False, "reason": "нет кнопки сохранения цены"}
    testid = btn.get_attribute("data-testid") or ""
    btn.click()
    return {"ok": True, "testid": testid, "card": card}


def api_models(app_url: str, connection_id: str) -> list[dict]:
    st, body = base.http_json(
        app_url + "/api/models?connection_id=" + connection_id, timeout=10
    )
    if st != 200 or not isinstance(body, dict):
        return []
    return list(body.get("models") or [])


def api_model(connection_id: str, app_url: str, model_id: str) -> dict | None:
    for item in api_models(app_url, connection_id):
        if item.get("model_id") == model_id:
            return item
    return None


def api_connection(app_url: str, connection_id: str) -> dict | None:
    st, body = base.http_json(app_url + "/api/connections", timeout=10)
    if st != 200 or not isinstance(body, dict):
        return None
    for item in body.get("connections") or []:
        if item.get("id") == connection_id:
            return item
    return None


def approx(value, expected, eps: float = 1e-6) -> bool:
    if value is None:
        return False
    try:
        return abs(float(value) - float(expected)) <= eps
    except (TypeError, ValueError):
        return False


def no_horizontal_overflow(page) -> tuple[bool, dict]:
    info = page.evaluate(
        """() => ({
          scrollWidth: document.documentElement.scrollWidth,
          innerWidth: window.innerWidth,
          overflow: document.documentElement.scrollWidth <= window.innerWidth + 1,
        })"""
    )
    return bool(info.get("overflow")), info


def tip_row_info(page) -> dict:
    """Позиции кнопки «Обновить список», её `?`-тултипа и селектора."""
    return page.evaluate(
        """() => {
          const rect = (el) => {
            if (!el) return null;
            const r = el.getBoundingClientRect();
            return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, width: r.width, height: r.height};
          };
          const btn = document.querySelector('[data-testid="refresh-prompt-models"]');
          const sel = document.querySelector('#prompt-gen-model');
          const field = document.querySelector('#prompt-gen-model-field');
          let tip = null;
          const wrap = btn ? btn.parentElement : null;
          if (wrap) tip = wrap.querySelector('.help-tip');
          if (!tip && field) tip = field.querySelector('.help-tip');
          return {
            btn: rect(btn),
            sel: rect(sel),
            tip: rect(tip),
            tipKey: tip ? (tip.getAttribute('data-help-key') || '') : null,
            fieldTipCount: field ? field.querySelectorAll('.help-tip').length : 0,
          };
        }"""
    )


def main(argv: list[str] | None = None) -> int:
    global STRICT
    parser = argparse.ArgumentParser(
        description="E2E: модели «Нового промпта», карточка цены, ошибка+повтор (mock).",
    )
    parser.add_argument(
        "--strict-ui", action="store_true",
        help="Отсутствие нового UI = FAIL (SKIP превращается в FAIL).",
    )
    args = parser.parse_args(argv)
    STRICT = bool(args.strict_ui)

    mock_port, app_port = free_port(), free_port()
    mock_url = f"http://127.0.0.1:{mock_port}"
    mock_base = mock_url + "/v1"
    app_url = f"http://127.0.0.1:{app_port}"
    mock_proc = studio_proc = None
    browser = None
    context = None
    log_mock = log_studio = None
    tmp = tempfile.TemporaryDirectory(prefix="gepa-models-ui-")
    run_root = Path(tmp.name)
    data_dir = run_root / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    log_path_mock = run_root / "mock.log"
    log_path_studio = run_root / "studio.log"
    try:
        log_mock = open(log_path_mock, "w", encoding="utf-8", errors="replace")
        log_studio = open(log_path_studio, "w", encoding="utf-8", errors="replace")
        mock_proc = subprocess.Popen(
            [sys.executable, str(MOCK_SCRIPT), "--port", str(mock_port), "--delay-ms", "120"],
            stdout=log_mock, stderr=subprocess.STDOUT, cwd=str(ROOT),
        )
        if not base.wait_until(
            lambda: base.http_request(mock_url + "/health", timeout=2)[0] == 200, 25.0
        ):
            ok(False, "mock не запустился")
            return 1
        env = os.environ.copy()
        env["PYTHONPATH"] = str(ROOT / "src") + os.pathsep + env.get("PYTHONPATH", "")
        env["PYTHONIOENCODING"] = "utf-8"
        for var in (
            "GEPA_STUDIO_AUTH_USER", "GEPA_STUDIO_AUTH_PASSWORD_HASH",
            "GEPA_STUDIO_SESSION_SECRET", "GEPA_STUDIO_ENABLE_LIVE",
            "GEPA_STUDIO_PROVIDER_MISTRAL_API_KEY",
        ):
            env.pop(var, None)
        studio_proc = subprocess.Popen(
            [sys.executable, "-m", "gepa_studio.app", "--port", str(app_port),
             "--enable-live", "--data-dir", str(data_dir), "--secret-store", "file"],
            stdout=log_studio, stderr=subprocess.STDOUT, cwd=str(ROOT), env=env,
        )
        if not base.wait_until(
            lambda: base.http_json(app_url + "/api/state", timeout=2)[0] == 200, 45.0
        ):
            ok(False, "студия не запустилась")
            return 1

        # --- подключение к mock: zai (primary, цена объявлена) + codestral --
        st, saved = base.http_json(
            app_url + "/api/connections/save",
            method="POST",
            payload=connection_payload(mock_base, name="Mock E2E models/timeout UI",
                                       api_key=base.TEST_KEY),
            headers=base.app_headers(),
            timeout=30,
        )
        ok(st == 200, f"mock-подключение создано (status={st})")
        if st != 200:
            return 1
        connection_id = str(
            ((saved or {}).get("connection") or {}).get("id")
            or (saved or {}).get("id")
            or ""
        )
        ok(bool(connection_id), f"connection_id получен ({connection_id})")
        if not connection_id:
            return 1
        conn_before = api_connection(app_url, connection_id) or {}
        conn_price_before = (
            conn_before.get("price_input_per_1m"),
            conn_before.get("price_output_per_1m"),
        )
        zai_entry = api_model(connection_id, app_url, MODEL_PRIMARY) or {}
        ok(approx(zai_entry.get("price_input_per_1m"), 0.1)
           and approx(zai_entry.get("price_output_per_1m"), 0.2),
           f"primary {MODEL_PRIMARY} имеет заявленную цену 0.1/0.2 "
           f"(получено {zai_entry.get('price_input_per_1m')}/{zai_entry.get('price_output_per_1m')})")
        ok(bool(zai_entry.get("is_primary")),
           f"{MODEL_PRIMARY} — основная модель подключения (is_primary={zai_entry.get('is_primary')})")
        ok(bool((api_model(connection_id, app_url, MODEL_REGISTRY_EXISTING) or {})),
           f"{MODEL_REGISTRY_EXISTING} есть в реестре моделей подключения")

        loaded = base._load_playwright()
        if loaded is None:
            ok(False, "Playwright недоступен")
            return 1
        sync_playwright, _ = loaded
        pw = sync_playwright().start()
        try:
            browser = pw.chromium.launch(channel="chrome", headless=True)
        except Exception:
            browser = pw.chromium.launch(channel="msedge", headless=True)
        context, page = base.make_context(
            browser, SCENARIO, width=1280, height=900, color_scheme="dark"
        )
        attach_listeners(page)
        base.goto_app(page, app_url)
        ok(ensure_new_prompt_open(page), "раздел «Новый промпт» открыт")

        # ==================================================================
        # MODELS-ALL-CHAT-IN-SELECT
        # ==================================================================
        state = wait_choices_ready(page, timeout=30.0)
        ok(not state.get("missing"), "селектор #prompt-gen-model есть на странице")
        ok(bool(state.get("selected")) and MODEL_PRIMARY in (state.get("selected") or {}).get("text", ""),
           f"по умолчанию выбран primary {MODEL_PRIMARY}: "
           f"{(state.get('selected') or {}).get('text', '')[:120]!r}")
        for model_id in REQUIRED_IN_SELECT:
            ok(option_for(state, model_id) is not None,
               f"в селекторе есть чатовая модель {model_id}")
        for model_id in FORBIDDEN_IN_SELECT:
            ok(option_for(state, model_id) is None,
               f"нечатовой модели {model_id} в селекторе нет")

        refresh_btn = refresh_button_locator(page)
        ok(refresh_btn is not None, "кнопка «Обновить список» видима")
        if refresh_btn is not None:
            btn_info = refresh_btn.evaluate(
                """el => {
                  const c = getComputedStyle(el);
                  return {
                    text: (el.textContent || '').trim(),
                    type: el.getAttribute('type') || '',
                    borderTopWidth: c.borderTopWidth,
                    borderTopStyle: c.borderTopStyle,
                    borderTopColor: c.borderTopColor,
                    ariaLabel: el.getAttribute('aria-label') || '',
                  };
                }"""
            )
            width_val = 0.0
            try:
                width_val = float(str(btn_info.get("borderTopWidth") or "0").replace("px", "") or 0)
            except ValueError:
                width_val = 0.0
            ok(width_val >= 1.0 and btn_info.get("borderTopStyle") == "solid",
               f"обводка кнопки «Обновить список»: {btn_info.get('borderTopWidth')} "
               f"{btn_info.get('borderTopStyle')} ({btn_info.get('borderTopColor')})")
            ok("Обновить список" in btn_info.get("text", ""),
               f"текст кнопки обновления: {btn_info.get('text')!r}")

        picked = base.select_model(page, MODEL_DEEPSEEK, timeout_ms=8000)
        ok(bool(picked.get("ok")), f"выбрана модель {MODEL_DEEPSEEK}: {picked}")
        refreshed, refresh_note = do_refresh_models(page)
        ok(refreshed, f"«Обновить список» отработала: {refresh_note[:120]}")
        state_after = select_state(page)
        selected_after = (state_after.get("selected") or {})
        ok(MODEL_DEEPSEEK in (selected_after.get("value") or "")
           or MODEL_DEEPSEEK in (selected_after.get("text") or ""),
           f"после обновления выбор остался {MODEL_DEEPSEEK}: {selected_after.get('text', '')[:140]!r}")
        opt_deepseek = option_for(state_after, MODEL_DEEPSEEK) or {}
        opt_text = str(opt_deepseek.get("text") or "").lower()
        ok("цена не указана" in opt_text or "цена не задана" in opt_text,
           f"в опции {MODEL_DEEPSEEK} есть пометка об отсутствии цены: "
           f"{opt_deepseek.get('text', '')[:160]!r}")
        ok(option_for(state_after, MODEL_PRIMARY) is not None
           and option_for(state_after, MODEL_REGISTRY_EXISTING) is not None,
           "после обновления в селекторе остались primary и модель реестра")
        ok(option_for(state_after, FORBIDDEN_IN_SELECT[0]) is None
           and option_for(state_after, FORBIDDEN_IN_SELECT[1]) is None,
           "после обновления нечатовые модели в селектор не попали")

        # ==================================================================
        # MODELS-SELECT-PRICE-NO-AUTOGEN
        # ==================================================================
        picked_price = base.select_model(page, MODEL_PRICE_TO_SET, timeout_ms=8000)
        ok(bool(picked_price.get("ok")), f"выбрана модель без цены {MODEL_PRICE_TO_SET}: {picked_price}")
        price_card = base.wait_any(
            page, ['[data-testid="price-required-card"]'], timeout_ms=8000, visible=True
        )
        ok(price_card is not None,
           "карточка цены появилась сразу после выбора модели (без «Создать промпт»)")
        if price_card is not None:
            card_btns = price_card.evaluate(
                """el => Array.from(el.querySelectorAll('button')).map(b => ({
                  testid: b.getAttribute('data-testid') || '',
                  text: (b.textContent || '').trim(),
                  visible: !!(b.offsetWidth || b.offsetHeight),
                }))"""
            )
            mode_a = [b for b in card_btns if b.get("testid") == "save-prompt-model-price"]
            if mode_a:
                ok(True, f"кнопка режима А: {mode_a[0].get('text')!r} "
                         f"(data-testid={mode_a[0].get('testid')})")
                ok("Сохранить цену" in str(mode_a[0].get("text") or "")
                   and "запустить" not in str(mode_a[0].get("text") or "").lower(),
                   f"текст кнопки режима А — «Сохранить цену»: {mode_a[0].get('text')!r}")
            elif STRICT:
                ok(False, f"нет кнопки data-testid=save-prompt-model-price: {card_btns}")
            else:
                skip("нет кнопки save-prompt-model-price (не strict-ui)")
            no_run_btn = price_card.locator('[data-testid="save-price-and-run"]').count() == 0
            ok(no_run_btn, "в режиме А нет кнопки «Сохранить цену и запустить»")

            # скриншот карточки цены в светлой теме (до сохранения)
            base.set_theme(page, "light")
            page.wait_for_timeout(250)
            ok(base.shot(page, SCREENSHOTS, "prompt-models-price-card-1280-light.png"),
               "скриншот prompt-models-price-card-1280-light.png сохранён")
            light_ok, light_info = no_horizontal_overflow(page)
            ok(light_ok, f"1280px светлая тема: нет горизонтального скролла {light_info}")
            base.set_theme(page, "dark")
            page.wait_for_timeout(250)

        chat_calls_before = int(mock_stats_full(mock_url).get("chat_calls") or 0)
        reqs_before_save = len(base.REQUESTS)
        saved_price = save_price_card(page, "0.2", "0.5")
        ok(bool(saved_price.get("ok")), f"карточка цены заполнена и сохранена: {saved_price}")
        page.wait_for_timeout(400)
        card_status_text = ""
        try:
            status_loc = page.locator('[data-testid="price-card-status"]').first
            if status_loc.count():
                card_status_text = str(status_loc.inner_text() or "").strip()
        except Exception:
            card_status_text = ""
        save_requests = [
            (r.get("method"), str(r.get("url", "")).split("/api", 1)[-1])
            for r in base.REQUESTS[reqs_before_save:]
            if r.get("scenario") == SCENARIO
        ]
        print("[info] статус карточки цены: " + repr(card_status_text)
              + " | запросы после клика: " + json.dumps(save_requests, ensure_ascii=False),
              flush=True)
        card_gone = base.wait_until(
            lambda: base.locator_first(
                page, ['[data-testid="price-required-card"]'], visible=True
            ) is None,
            20.0,
        )
        ok(card_gone, "после сохранения карточка цены исчезла/скрыта")
        page.wait_for_timeout(400)
        state_priced = select_state(page)
        sel_after_price = state_priced.get("selected") or {}
        ok(MODEL_PRICE_TO_SET in (sel_after_price.get("text") or "")
           or MODEL_PRICE_TO_SET in (sel_after_price.get("value") or ""),
           f"выбранной осталась {MODEL_PRICE_TO_SET}: "
           f"{sel_after_price.get('text', '')[:140]!r}")
        meta_text = ""
        meta_loc = page.locator('[data-testid="prompt-model-meta"]').first
        try:
            if meta_loc.count():
                meta_text = str(meta_loc.inner_text() or "")
        except Exception:
            meta_text = ""
        ok("0.2" in meta_text and "0.5" in meta_text,
           f"мета модели показывает сохранённые цены 0.2/0.5: {meta_text[:160]!r}")
        chat_calls_after = int(mock_stats_full(mock_url).get("chat_calls") or 0)
        ok(chat_calls_after == chat_calls_before,
           f"сохранение цены не запустило генерацию (chat_calls {chat_calls_before} → {chat_calls_after})")

        priced_entry = api_model(connection_id, app_url, MODEL_PRICE_TO_SET) or {}
        ok(approx(priced_entry.get("price_input_per_1m"), 0.2),
           f"API: {MODEL_PRICE_TO_SET}.price_input_per_1m = 0.2 "
           f"(получено {priced_entry.get('price_input_per_1m')!r})")
        ok(approx(priced_entry.get("price_output_per_1m"), 0.5),
           f"API: {MODEL_PRICE_TO_SET}.price_output_per_1m = 0.5 "
           f"(получено {priced_entry.get('price_output_per_1m')!r})")
        ok(priced_entry.get("is_primary") is False,
           f"API: {MODEL_PRICE_TO_SET}.is_primary = false (получено {priced_entry.get('is_primary')!r})")
        conn_after = api_connection(app_url, connection_id) or {}
        conn_price_after = (
            conn_after.get("price_input_per_1m"),
            conn_after.get("price_output_per_1m"),
        )
        ok(conn_price_after == conn_price_before,
           f"цена подключения не изменилась: {conn_price_before} → {conn_price_after}")

        # ==================================================================
        # GEN-ERROR-CLEAN-STATE-AND-RETRY
        # ==================================================================
        mock_reset(mock_url)
        picked_zai = base.select_model(page, MODEL_PRIMARY, timeout_ms=8000)
        ok(bool(picked_zai.get("ok")), f"выбрана primary-модель {MODEL_PRIMARY}: {picked_zai}")
        page.wait_for_timeout(350)
        ok(base.locator_first(page, ['[data-testid="price-required-card"]'], visible=True) is None,
           "у primary цена заявлена — карточка цены не появляется")

        ok(base.fill_task(page, TASK_TEXT), "поле сырья заполнено текстом с маркером PROMPT_FAIL_ONCE_500")
        tasks_posts_before_gen = len(TASKS_POSTS)
        prompt_posts_before_gen = len(PROMPT_TASK_IDS)
        ok(base.click_generate(page), "нажата «Создать промпт»")
        first_attempt = confirm_or_error(page, total_timeout=45.0)
        ok(int(first_attempt.get("confirmed") or 0) >= 1,
           f"план подтверждения платного запроса показан и подтверждён "
           f"(кликов: {first_attempt.get('confirmed')})")
        error_card = first_attempt.get("error")
        ok(error_card is not None, "после сбоя mock (500) показана карточка ошибки")
        if error_card is not None:
            retry_btn = error_card.locator('[data-testid="retry-prompt-generate"]').first
            ok(retry_btn.count() > 0 and retry_btn.is_visible(),
               "внутри карточки ошибки есть кнопка «Повторить» (data-testid=retry-prompt-generate)")
            try:
                err_text = error_card.inner_text()
            except Exception:
                err_text = ""
            print("[info] текст карточки ошибки: " + " ".join(err_text.split())[:300], flush=True)
        budget_confirms = page.evaluate(
            """() => {
              const boxes = Array.from(document.querySelectorAll('.budget-confirm, [data-testid="budget-confirm"]'));
              const visible = boxes.filter(el => {
                const r = el.getBoundingClientRect();
                return r.width > 0 && r.height > 0;
              });
              return {total: boxes.length, visible: visible.length};
            }"""
        )
        ok(int(budget_confirms.get("visible") or 0) == 0
           and int(budget_confirms.get("total") or 0) == 0,
           f"после ошибки в DOM нет .budget-confirm: {budget_confirms}")
        body_text = ""
        try:
            body_text = page.inner_text("body")
        except Exception:
            body_text = ""
        ok("Отправляем запрос к модели" not in body_text,
           "после ошибки в тексте страницы нет «Отправляем запрос к модели»")
        ok(base.locator_first(page, ['[data-testid="prompt-result"]'], visible=True) is None,
           "после ошибки промпт ещё не показан (чистое состояние)")
        task_id = PROMPT_TASK_IDS[-1] if len(PROMPT_TASK_IDS) > prompt_posts_before_gen else ""
        ok(bool(task_id), f"task_id взят из POST /api/tasks/{{id}}/prompt ({task_id})")

        # скриншот карточки ошибки в тёмной теме
        base.set_theme(page, "dark")
        page.wait_for_timeout(250)
        ok(base.shot(page, SCREENSHOTS, "prompt-models-error-1280-dark.png"),
           "скриншот prompt-models-error-1280-dark.png сохранён")

        tasks_posts_before_retry = len(TASKS_POSTS)
        check = mock_stats_full(mock_url)
        log_before_retry = list(check.get("calls_log") or [])
        ok(len(log_before_retry) >= 1,
           f"mock записал вызов с ответом 500 в calls_log (записей: {len(log_before_retry)})")
        failed_logged_with_text = any(
            FAIL_MARKER in "\n".join(str(m.get("content") or "") for m in (entry.get("messages") or []))
            for entry in log_before_retry
        )
        ok(failed_logged_with_text,
           "calls_log для ответа 500 содержит текст запроса (с маркером PROMPT_FAIL_ONCE_500)")

        retry_loc = base.wait_any(
            page, ['[data-testid="retry-prompt-generate"]'], timeout_ms=5000, visible=True
        )
        ok(retry_loc is not None, "кнопка «Повторить» доступна для клика")
        if retry_loc is not None:
            retry_loc.click()
            confirmed_again = confirm_until_prompt(page, total_timeout=60.0)
            page.wait_for_timeout(200)
            prompt_result = base.wait_until(
                lambda: base.locator_first(
                    page, ['[data-testid="prompt-result"]'], visible=True
                ) is not None,
                30.0,
            )
            ok(prompt_result,
               f"после «Повторить» промпт пришёл (подтверждений плана: {confirmed_again})")
            out, out_text = base.wait_prompt_output(page, timeout_ms=15000)
            ok(out is not None and "MOCK_LLM_TAILORED_PROMPT" in out_text,
               f"в результате модельный промпт mock: {len(out_text)} символов")
            versions_ok = base.wait_until(
                lambda: page.locator('#versions-list [data-testid="version-row"]').count() >= 1,
                15.0,
            )
            versions_text = ""
            try:
                versions_text = str(page.locator("#versions-list").inner_text() or "")
            except Exception:
                versions_text = ""
            ok(versions_ok and ("1" in versions_text),
               f"в #versions-list есть версия №1: {versions_text[:120]!r}")
            row_texts = page.evaluate(
                """() => Array.from(document.querySelectorAll('#versions-list [data-testid="version-row"]'))
                    .map(el => (el.textContent || '').replace(/\\s+/g, ' ').trim().slice(0, 120))"""
            )
            ok(any("№1" in str(t) or "№ 1" in str(t) or "Версия 1" in str(t) for t in (row_texts or [])),
               f"строка версии помечена №1: {row_texts}")
        ok(len(TASKS_POSTS) == tasks_posts_before_retry,
           f"повтор не создал новую задачу (POST /api/tasks: было {tasks_posts_before_retry}, "
           f"стало {len(TASKS_POSTS)})")

        # --- calls_log: нет признаков ACE/improve в запросах генерации -----
        after = mock_stats_full(mock_url)
        calls_log = list(after.get("calls_log") or [])
        ok(len(calls_log) > len(log_before_retry),
           f"после повтора mock получил новые chat-запросы ({len(log_before_retry)} → {len(calls_log)})")
        improve_hits: list[str] = []
        for entry in calls_log:
            joined = "\n".join(
                str(m.get("content") or "") for m in (entry.get("messages") or [])
            ).lower()
            for token in _IMPROVE_FORBIDDEN:
                if token in joined:
                    improve_hits.append(f"{token} (model={entry.get('model')})")
        ok(not improve_hits,
           f"в calls_log нет признаков ACE/improve: {improve_hits[:4]}")
        # Тела POST /prompt тоже не должны содержать improve-полей.
        prompt_posts = [
            r for r in base.PROMPT_REQUESTS
            if r.get("scenario") == SCENARIO
        ]
        improve_fields = []
        for request in prompt_posts:
            body = request.get("body") or {}
            if isinstance(body, dict):
                if body.get("improve"):
                    improve_fields.append("improve=true")
                if str(body.get("base_prompt_text") or "").strip():
                    improve_fields.append("base_prompt_text")
                if str(body.get("improve_note") or "").strip():
                    improve_fields.append("improve_note")
        ok(not improve_fields and len(prompt_posts) >= 2,
           f"тела POST /prompt без improve-полей (запросов: {len(prompt_posts)}, "
           f"лишние поля: {improve_fields[:4]})")

        # ==================================================================
        # MODELS-UI-CLEAN-SCREENSHOTS
        # ==================================================================
        page.set_viewport_size({"width": 1280, "height": 900})
        page.wait_for_timeout(250)
        base.set_theme(page, "dark")
        page.wait_for_timeout(250)
        ok(base.shot(page, SCREENSHOTS, "prompt-models-select-1280-dark.png"),
           "скриншот prompt-models-select-1280-dark.png сохранён")
        dark_ok, dark_info = no_horizontal_overflow(page)
        ok(dark_ok, f"1280px тёмная тема: нет горизонтального скролла {dark_info}")
        base.set_theme(page, "light")
        page.wait_for_timeout(250)
        light_ok2, light_info2 = no_horizontal_overflow(page)
        ok(light_ok2, f"1280px светлая тема: нет горизонтального скролла {light_info2}")
        base.set_theme(page, "dark")
        page.wait_for_timeout(200)

        page.set_viewport_size({"width": 380, "height": 844})
        page.wait_for_timeout(350)
        base.shot(page, SCREENSHOTS, "prompt-models-mobile-380-dark.png")
        ok((SCREENSHOTS / "prompt-models-mobile-380-dark.png").exists(),
           "скриншот prompt-models-mobile-380-dark.png сохранён")
        mobile_ok, mobile_info = no_horizontal_overflow(page)
        ok(mobile_ok, f"380px тёмная тема: нет горизонтального скролла {mobile_info}")
        tip_info = tip_row_info(page)
        print("[info] 380px геометрия строки модели: " + json.dumps(tip_info, ensure_ascii=False),
              flush=True)
        tip_rect = tip_info.get("tip") or {}
        btn_rect = tip_info.get("btn") or {}
        sel_rect = tip_info.get("sel") or {}
        same_row = (
            bool(tip_rect) and bool(btn_rect)
            and float(tip_rect.get("top", 1e9)) < float(btn_rect.get("bottom", 0)) + 2
            and float(tip_rect.get("bottom", 0)) > float(btn_rect.get("top", 1e9)) - 2
        )
        ok(bool(tip_rect),
           f"`?`-тултип рядом с кнопкой «Обновить список» найден (data-help-key="
           f"{tip_info.get('tipKey')!r})")
        ok(same_row,
           f"на 380px `?`-тултип в одной строке с кнопкой (не одинокой строкой): "
           f"btn={btn_rect}, tip={tip_rect}")
        same_row_with_sel = (
            bool(tip_rect) and bool(sel_rect)
            and float(tip_rect.get("top", 1e9)) < float(sel_rect.get("bottom", 0)) + 2
            and float(tip_rect.get("bottom", 0)) > float(sel_rect.get("top", 1e9)) - 2
        )
        ok(same_row or same_row_with_sel,
           "на 380px `?`-тултип рядом с селектором/кнопкой в одном ряду")
        ok(float(sel_rect.get("width", 0)) > 120 if sel_rect else False,
           f"на 380px селектор модели не сжат в ноль: width={sel_rect.get('width') if sel_rect else None}")
        page.set_viewport_size({"width": 1280, "height": 900})
        page.wait_for_timeout(250)

        # --- чистота --------------------------------------------------------
        errs = [e for e in base.PAGE_ERRORS if e.get("scenario") == SCENARIO]
        ok(not errs, f"0 pageerror в сценарии: {errs[:2]}")
        content = page.content()
        ok("safeDomId" not in content, "в DOM нет строки safeDomId")
        ok("is not defined" not in content, "в DOM нет «is not defined»")
        storage = page.evaluate(
            """() => ({
              local: window.localStorage ? window.localStorage.length : -1,
              session: window.sessionStorage ? window.sessionStorage.length : -1,
            })"""
        )
        ok(int(storage.get("local", -1)) == 0 and int(storage.get("session", -1)) == 0,
           f"localStorage и sessionStorage пусты: {storage}")
        external = [
            r for r in base.REQUESTS
            if r.get("scenario") == SCENARIO
            and not str(r.get("url", "")).startswith(app_url)
            and not str(r.get("url", "")).startswith(("about:", "data:", "blob:"))
        ]
        ok(not external, f"внешних запросов из браузера нет: {external[:2]}")
        for name in (
            "prompt-models-select-1280-dark.png",
            "prompt-models-price-card-1280-light.png",
            "prompt-models-error-1280-dark.png",
            "prompt-models-mobile-380-dark.png",
        ):
            ok((SCREENSHOTS / name).exists(), f"скриншот {name} существует на диске")

        print(f"PASS {PASSES} / FAIL {FAILS} / SKIP {SKIPS}", flush=True)
        if PROBLEMS:
            print("Проблемы:", flush=True)
            for item in PROBLEMS[:30]:
                print(" - " + item, flush=True)
        return 0 if FAILS == 0 else 1
    finally:
        try:
            if context is not None:
                context.close()
        except Exception:
            pass
        try:
            if browser is not None:
                browser.close()
        except Exception:
            pass
        for proc in (studio_proc, mock_proc):
            if proc is not None:
                base.terminate(proc)
        try:
            if FAILS:
                if log_studio is not None:
                    log_studio.flush()
                if log_path_studio.exists():
                    tail = log_path_studio.read_text(encoding="utf-8", errors="replace")[-20000:]
                    if tail.strip():
                        print("[studio.log tail]\n" + tail, flush=True)
                print("[browser requests] " + json.dumps(
                    [(r.get("method"), str(r.get("url", "")).split("/api", 1)[-1])
                     for r in base.REQUESTS if r.get("scenario") == SCENARIO],
                    ensure_ascii=False), flush=True)
        except Exception:
            pass
        try:
            if log_mock is not None:
                log_mock.close()
            if log_studio is not None:
                log_studio.close()
        except Exception:
            pass
        try:
            tmp.cleanup()
        except Exception as exc:  # noqa: BLE001
            print(f"[warn] не удалось удалить временный каталог: {type(exc).__name__}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
