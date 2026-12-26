#!/usr/bin/env python
"""E2E: «Очистить поле» и синхронное удаление версий промпта (локальный mock).

Сценарии:
  DELETE-UI:
   1) 3 версии (профессиональная генерация + 2 улучшения) через mock;
      «Очистить поле» очищает левый textarea, правая карточка и версии целы;
   2) удаление справа: первый клик — inline-подтверждение, «Отмена» сохраняет
      версию; подтверждение удаляет её из правого поля, списка, GET versions и
      селектов сравнения; справа автоматически показывается соседняя версия;
   3) удаление из списка версий выбранной строки синхронно убирает её справа;
   4) удаление последней версии: правый чистый пустой стейт, левое поле
      очищено, список «Версий пока нет», после reload версия не возвращается;
   5) скриншоты dark/light 1280 и 380 с открытым подтверждением; обводки
      кнопок >= 1px solid; нет горизонтального скролла и pageerror.

Запуск::

    ./.venv/Scripts/python.exe scripts/e2e/test_prompt_delete_ui.py
"""

from __future__ import annotations

import json
import os
import shutil
import socket
import subprocess
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_ai_ux as base  # noqa: E402

MOCK_SCRIPT = Path(__file__).resolve().parent / "mock_openai.py"
TMP_ROOT = ROOT / ".bb" / "tmp" / "fleet-next"
SCREENSHOTS = ROOT / "docs" / "assets" / "screenshots"
TASK_TEXT = "Промпт для кофейни: вежливо отвечай на вопросы гостей и не выдумывай цены"
IMPROVE_NOTE = "Добавь критерии проверки и короткие абзацы"

PROBLEMS: list[str] = []


def ok(condition: bool, message: str) -> None:
    if not condition:
        PROBLEMS.append(message)
        print("[FAIL] " + message, flush=True)
    else:
        print("[PASS] " + message, flush=True)


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def version_rows(page):
    return page.locator('#versions-list [data-testid="version-row"]')


def selected_version_row(page):
    rows = version_rows(page)
    for i in range(rows.count()):
        row = rows.nth(i)
        try:
            if "selected" in (row.get_attribute("class") or ""):
                return row
        except Exception:
            continue
    return None


def current_versions(page):
    return page.evaluate(
        """async () => {
          const r = await fetch('api/tasks/' + encodeURIComponent(window.__gepaTaskId || ''), {credentials:'same-origin'});
          return r.status;
        }"""
    )


def main() -> int:
    run_root = TMP_ROOT / ("delete_ui_" + uuid.uuid4().hex[:8])
    data_dir = run_root / "data"
    run_root.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    mock_port, app_port = free_port(), free_port()
    mock_url = f"http://127.0.0.1:{mock_port}"
    mock_base = mock_url + "/v1"
    app_url = f"http://127.0.0.1:{app_port}"
    log_mock = open(run_root / "mock.log", "w", encoding="utf-8", errors="replace")
    log_studio = open(run_root / "studio.log", "w", encoding="utf-8", errors="replace")
    mock_proc = studio_proc = None
    browser = None
    context = None
    try:
        mock_proc = subprocess.Popen(
            [sys.executable, str(MOCK_SCRIPT), "--port", str(mock_port)],
            stdout=log_mock, stderr=subprocess.STDOUT, cwd=str(ROOT),
        )
        if not base.wait_until(lambda: base.http_request(mock_url + "/health", timeout=2)[0] == 200, 20.0):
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
        if not base.wait_until(lambda: base.http_json(app_url + "/api/state", timeout=2)[0] == 200, 40.0):
            ok(False, "студия не запустилась")
            return 1
        st, saved = base.create_connection(app_url, mock_base, name="Mock E2E delete UI")
        ok(st == 200, f"mock-подключение создано (status={st})")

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
        sid = "delete-ui"
        context, page = base.make_context(browser, sid, width=1280, height=900, color_scheme="dark")
        base.goto_app(page, app_url)
        page.wait_for_timeout(500)
        # Дождаться загрузки списка моделей (теперь он собирается из двух запросов).
        base.wait_until(
            lambda: page.evaluate(
                "() => { const s = document.querySelector('#prompt-gen-model'); return !!(s && s.options && s.options.length && s.value); }"
            ), 10.0,
        )

        # --- 3 версии: генерация (профессиональный режим) + 2 улучшения -------
        ok(base.fill_task(page, TASK_TEXT), "поле сырья заполнено")
        ok(base.click_generate(page), "нажата «Создать промпт»")
        base.maybe_confirm_paid(page, 7000)
        out, first_text = base.wait_prompt_output(page, timeout_ms=45000)

        # Если у модели нет цены — заполнить карточку цены (priced-model-1 имеет цену, но на всякий случай).
        price_card = base.wait_any(page, base.SEL["price_card"], timeout_ms=800, visible=True)
        if price_card is not None:
            filled, fill_note, _ = base._fill_price_card(page, 0.5, 1.5)
            if filled:
                save_btn = base.wait_any(page, base.SEL["save_price_run"], timeout_ms=4000, visible=True)
                if save_btn is not None:
                    save_btn.click()
            base.maybe_confirm_paid(page, 7000)
            out, first_text = base.wait_prompt_output(page, timeout_ms=45000)
        ok(out is not None and bool(first_text.strip()), "первый промпт получен в правой карточке")
        base.wait_until(lambda: version_rows(page).count() >= 1, 8.0)
        ok(version_rows(page).count() == 1, f"после генерации 1 версия (сейчас {version_rows(page).count()})")

        task_id = None
        st, tasks_body = base.http_json(app_url + "/api/tasks", headers=base.app_headers(), timeout=10)
        if st == 200 and isinstance(tasks_body, dict) and tasks_body.get("tasks"):
            task_id = tasks_body["tasks"][0].get("task_id")
        ok(bool(task_id), f"task_id получен из /api/tasks ({task_id})")

        improve_btn = base.wait_any(page, ['[data-testid="prompt-improve-btn"]'], timeout_ms=8000, visible=True)
        ok(improve_btn is not None, "кнопка «Улучшить» видна")
        for n in (2, 3):
            before = version_rows(page).count()
            note_input = base.wait_any(page, ['[data-testid="improve-note"]'], timeout_ms=4000, visible=True)
            improve_now = base.wait_any(page, ['[data-testid="prompt-improve-btn"]'], timeout_ms=4000, visible=True)
            if note_input is None or improve_now is None:
                ok(False, "нет поля improve-note или кнопки «Улучшить»")
                break
            note_input.fill(IMPROVE_NOTE)
            improve_now.click()
            base.maybe_confirm_paid(page, 7000)
            if not base.wait_until(lambda: version_rows(page).count() >= before + 1, 20.0):
                ok(False, f"улучшение не добавило версию (было {before}, стало {version_rows(page).count()})")
                break
            page.wait_for_timeout(300)
        ok(version_rows(page).count() == 3, f"создано 3 версии (сейчас {version_rows(page).count()})")

        # --- «Очистить поле»: левое поле очищается, справа всё остаётся --------
        clear_btn = base.wait_any(page, ['[data-testid="clear-task-input"]'], timeout_ms=4000, visible=True)
        ok(clear_btn is not None, "кнопка «Очистить поле» видна")
        if clear_btn is not None:
            clear_btn.click()
            page.wait_for_timeout(250)
            left_value = page.locator('[data-testid="task-input"]').input_value()
            ok(left_value == "", f"«Очистить поле» очистило левый textarea (value={left_value[:30]!r})")
            ok(version_rows(page).count() == 3, "после «Очистить поле» все 3 версии сохранены")
            out_now = base.locator_first(page, base.SEL["prompt_output"], visible=True)
            ok(out_now is not None and len(out_now.inner_text().strip()) > 20, "правый промпт не исчез после «Очистить поле»")
            ok("safeDomId" not in page.content() and "Версии недоступны" not in page.content(),
               "в списке версий нет ошибки safeDomId / «Версии недоступны»")

        def api_versions():
            if not task_id:
                return []
            st, body = base.http_json(app_url + f"/api/tasks/{task_id}/versions", timeout=10)
            if st != 200 or not isinstance(body, dict):
                return []
            return body.get("versions") or []

        # --- Удаление справа: отмена, затем подтверждение ---------------------
        initial_versions = api_versions()
        selected_row = selected_version_row(page)
        selected_id = selected_row.get_attribute("data-version-id") if selected_row is not None else None
        selected_num = None
        if selected_row is not None:
            try:
                selected_num = selected_row.inner_text()
            except Exception:
                pass
        text_before_delete = (base.locator_first(page, base.SEL["prompt_output"], visible=True).inner_text()
                              if base.locator_first(page, base.SEL["prompt_output"], visible=True) is not None else "")
        delete_btn = base.wait_any(page, ['[data-testid="delete-prompt-version"]'], timeout_ms=4000, visible=True)
        ok(delete_btn is not None, "кнопка «Удалить» в правой карточке видна")
        if delete_btn is not None:
            delete_btn.click()
            confirm_box = base.wait_any(page, ['[data-testid="version-delete-confirm"]'], timeout_ms=4000, visible=True)
            ok(confirm_box is not None, "первый клик «Удалить» показал inline-подтверждение")
            for sel in ('[data-testid="delete-prompt-version"]', '[data-testid="confirm-delete-version"]',
                        '[data-testid="cancel-delete-version"]'):
                cs = page.locator(sel).first.evaluate(
                    "el => { const c = getComputedStyle(el); return {w: c.borderTopWidth, s: c.borderTopStyle, color: c.borderTopColor, bg: c.backgroundColor}; }"
                )
                ok(cs["s"] == "solid" and float(str(cs["w"]).replace("px", "") or 0) >= 1,
                   f"обводка {sel}: {cs['w']} {cs['s']}")
            base.set_theme(page, "dark")
            base.shot(page, SCREENSHOTS, "delete-ui-confirm-1280-dark.png")
            base.set_theme(page, "light")
            base.shot(page, SCREENSHOTS, "delete-ui-confirm-1280-light.png")
            page.set_viewport_size({"width": 380, "height": 844})
            page.wait_for_timeout(250)
            base.shot(page, SCREENSHOTS, "delete-ui-confirm-380-light.png")
            no_overflow_light = page.evaluate("() => document.documentElement.scrollWidth <= window.innerWidth + 1")
            ok(no_overflow_light, "на 380px (светлая тема) нет горизонтального скролла с подтверждением")
            base.set_theme(page, "dark")
            base.shot(page, SCREENSHOTS, "delete-ui-confirm-380-dark.png")
            page.set_viewport_size({"width": 1280, "height": 900})
            page.wait_for_timeout(200)
            base.set_theme(page, "dark")
            cancel_btn = base.wait_any(page, ['[data-testid="cancel-delete-version"]'], timeout_ms=3000, visible=True)
            if cancel_btn is not None:
                cancel_btn.click()
                page.wait_for_timeout(250)
            ok(version_rows(page).count() == 3, "«Отмена» не удалила версию")
            # Настоящее удаление
            base.wait_any(page, ['[data-testid="delete-prompt-version"]'], timeout_ms=4000, visible=True).click()
            confirm_btn = base.wait_any(page, ['[data-testid="confirm-delete-version"]'], timeout_ms=4000, visible=True)
            ok(confirm_btn is not None, "повторный клик снова показал подтверждение")
            if confirm_btn is not None:
                confirm_btn.click()
            removed = base.wait_until(lambda: version_rows(page).count() == 2, 15.0)
            ok(removed, f"после подтверждения осталось 2 версии (сейчас {version_rows(page).count()})")
            page.wait_for_timeout(350)
            remaining_ids = [v["version_id"] for v in api_versions()]
            ok(bool(selected_id) and selected_id not in remaining_ids,
               f"удалённая версия {selected_id} исчезла из GET /api/tasks/{{id}}/versions")
            out_now = base.locator_first(page, base.SEL["prompt_output"], visible=True)
            text_after = out_now.inner_text() if out_now is not None else ""
            status_text = page.locator('#versions-status').inner_text()
            ok(bool(text_after.strip()) and ("Показана версия" in status_text or text_after != text_before_delete),
               f"справа автоматически показана соседняя оставшаяся версия ({status_text[:80]})")
            ok(selected_version_row(page) is not None
               and selected_version_row(page).get_attribute("data-version-id") != selected_id,
               "активная строка в списке версий совпадает с показанной справа")
            compare_values = page.evaluate(
                "() => Array.from(document.querySelectorAll('#compare-a option, #compare-b option')).map(o => o.value)"
            )
            ok(selected_id not in compare_values, "селекты сравнения не ссылаются на удалённый id")
            ok("safeDomId" not in page.content() and "Версии недоступны" not in page.content(),
               "после удаления нет safeDomId/ReferenceError в списке версий")

        # --- Удаление из списка версий выбранной строки ----------------------
        row = selected_version_row(page)
        ok(row is not None, "выбранная строка версии найдена")
        if row is not None:
            row_id = row.get_attribute("data-version-id")
            row_del = row.locator('[data-testid="delete-version-item"]').first
            ok(row_del.count() > 0, "у пункта списка есть кнопка удаления")
            if not row_del.is_visible():
                dbg = page.evaluate("""() => {
                  const row = document.querySelector('#versions-list [data-testid="version-row"].selected') || document.querySelector('#versions-list [data-testid="version-row"]');
                  const btn = row ? row.querySelector('[data-testid="delete-version-item"]') : null;
                  const chain = [];
                  let n = btn;
                  while (n && n !== document.body) {
                    const cs = getComputedStyle(n); const r = n.getBoundingClientRect();
                    chain.push({tag:n.tagName, cls:String(n.className).slice(0,60), display:cs.display, vis:cs.visibility, w:r.width, h:r.height, overflow:cs.overflow});
                    n = n.parentElement;
                  }
                  return {hash: location.hash, active: Array.from(document.querySelectorAll('.app-section')).filter(s=>!s.hidden).map(s=>s.id), chain};
                }""")
                ok(False, f"кнопка удаления в строке не видна: {dbg}")
                raise RuntimeError("row delete invisible")
            out_before = base.locator_first(page, base.SEL["prompt_output"], visible=True).inner_text()
            row_del.click()
            confirm_btn = base.wait_any(page, ['[data-testid="confirm-delete-version"]'], timeout_ms=4000, visible=True)
            ok(confirm_btn is not None, "удаление из списка показывает inline-подтверждение")
            if confirm_btn is not None:
                confirm_btn.click()
            ok(base.wait_until(lambda: version_rows(page).count() == 1, 15.0),
               f"удаление из списка оставило 1 версию (сейчас {version_rows(page).count()})")
            page.wait_for_timeout(350)
            remaining = api_versions()
            ok(bool(row_id) and all(v["version_id"] != row_id for v in remaining),
               "версия из списка удалена на сервере")
            out_after = base.locator_first(page, base.SEL["prompt_output"], visible=True)
            ok(out_after is not None and out_after.inner_text() != out_before,
               "удалённая из списка выбранная версия синхронно сменилась справа")
            page.set_viewport_size({"width": 1280, "height": 900})
            page.wait_for_timeout(250)

        # --- Удаление последней оставшейся версии ----------------------------
        last_delete = base.wait_any(page, ['[data-testid="delete-prompt-version"]'], timeout_ms=4000, visible=True)
        ok(last_delete is not None, "кнопка удаления последней версии видна")
        if last_delete is not None:
            last_delete.click()
            confirm_btn = base.wait_any(page, ['[data-testid="confirm-delete-version"]'], timeout_ms=4000, visible=True)
            if confirm_btn is not None:
                confirm_btn.click()
            ok(base.wait_until(lambda: version_rows(page).count() == 0, 15.0),
               f"последняя версия удалена, список пуст (сейчас {version_rows(page).count()})")
            page.wait_for_timeout(400)
            ok(not api_versions(), "на сервере не осталось версий задачи")
            left_value = page.locator('[data-testid="task-input"]').input_value()
            ok(left_value == "", f"после удаления последней версии левое поле очищено (value={left_value[:30]!r})")
            ok(base.locator_first(page, base.SEL["prompt_output"], visible=True) is None,
               "правая карточка результата исчезла (чистый пустой стейт)")
            empty_state = base.locator_first(page, ['#prompt-empty-state', '.prompt-empty-state'], visible=True)
            ok(empty_state is not None, "справа показан пустой исходный стейт")
            versions_text = page.locator('#versions-list').inner_text()
            ok("Версий пока нет" in versions_text or "версий нет" in versions_text.lower(),
               f"список версий показывает пустое состояние: {versions_text[:80]!r}")
            page.reload(wait_until="domcontentloaded")
            page.wait_for_timeout(500)
            ok(page.locator('[data-testid="task-input"]').input_value() == "",
               "после reload левое поле пустое")
            ok(base.locator_first(page, base.SEL["prompt_output"], visible=True) is None,
               "после reload удалённый промпт не вернулся справа")
            ok(not api_versions(), "после reload GET versions по-прежнему пуст")

        # --- Обводки и чистота ----------------------------------------------
        border_checks = page.evaluate(
            """() => {
              const selectors = ['[data-testid="clear-task-input"]', '#btn-submit-task'];
              const out = [];
              for (const sel of selectors) {
                const el = document.querySelector(sel);
                if (!el) { out.push({sel, missing: true}); continue; }
                const cs = getComputedStyle(el);
                out.push({sel, width: cs.borderTopWidth, style: cs.borderTopStyle, color: cs.borderTopColor, bg: cs.backgroundColor});
              }
              return out;
            }"""
        )
        for item in border_checks:
            if item.get("missing"):
                continue
            ok(item["style"] == "solid" and float(str(item["width"]).replace("px", "") or 0) >= 1,
               f"обводка {item['sel']}: {item['width']} {item['style']}")
        errs = [e for e in base.PAGE_ERRORS if e.get("scenario") == "delete-ui"]
        ok(not errs, f"0 pageerror: {errs[:1]}")
        ok("safeDomId" not in page.content() and "is not defined" not in page.content(),
           "в DOM нет safeDomId/is not defined")
        external = [r for r in base.REQUESTS if r.get("scenario") == "delete-ui"
                    and not r.get("url", "").startswith(app_url)]
        ok(not external, f"внешних запросов нет ({external[:1]})")
        return 0 if not PROBLEMS else 1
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
            log_mock.close()
            log_studio.close()
        except Exception:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
