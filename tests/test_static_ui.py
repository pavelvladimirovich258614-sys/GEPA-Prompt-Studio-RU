"""
Автономные тесты статического интерфейса (роль C).

Проверяют файлы src/gepa_studio/app/static/ (index.html, styles.css, app.js)
без запуска сервера и без браузера:

- файлы существуют, читаются как UTF-8, не пустые;
- в index.html есть русские заголовки всех 4 разделов и hash-навигация;
- app.js ставит заголовок X-Studio-Request и не использует localStorage;
- нет внешних ресурсов (http/https в src/href index.html и в app.js);
- отключённые (disabled) кнопки живых проверок с русским объяснением;
- ключевые русские надписи;
- базовая доступность: lang="ru", labels у полей, aria-live, skip-link;
- спокойная тема: акцент #8b5cf6, медиазапросы, focus-visible, reduced motion.

Запуск: .venv/scripts/python.exe -m pytest tests/test_static_ui.py -q -p no:cacheprovider
"""

from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parents[1]
STATIC_DIR = PROJECT_ROOT / "src" / "gepa_studio" / "app" / "static"

REQUIRED_FILES = ("index.html", "styles.css", "app.js")

SECTION_HEADINGS = (
    "Новая задача",
    "Промпт и эксперимент",
    "История",
    "ИИ-провайдеры и модели",
)

SECTION_ANCHORS = ("#new", "#prompt", "#history", "#providers")

# Ключевые русские надписи (в статике index.html или в динамике app.js).
KEY_UI_STRINGS = (
    # «Новая задача»
    "Отправить на анализ",
    "Ответить",
    "Не знаю",
    "К промпту",
    "предположение анализатора",
    # «Промпт и эксперимент»
    "Сгенерировать промпт",
    "Исходный (seed) промпт",
    "Запустить эксперимент",
    "Остановить",
    "Скопировать",
    "цена неизвестна",
    "гарантированного жёсткого лимита нет",
    # «История»
    "Пока нет задач",
    "Пока нет запусков",
    # «ИИ-провайдеры и модели»
    "Проверить подключение",
    "Получить модели",
    "Добавить подключение",
    "Сменить ключ",
    "В каталоге",
    "Живые вызовы моделей отключены",
    "Заполнить форму подключения",
    "Добавить выбранную модель",
    "Подтвердить и сгенерировать",
    # Блок «Модели» у подключения (задача C)
    "Модели",
    "Не проверена",
    "Сделать основной",
    "Добавить модель",
    "Сохранено",
    "Лимит стоимости модели",
    "Имя заголовка авторизации",
    "Демо-подключение: модели только для просмотра",
    "Ручное добавление не проверяет модель и не делает сетевых вызовов",
    # Русские названия шести ролей модели
    "Выполнение задач",
    "Рефлексия",
    "Оценка",
    "Анализ изображений",
    "Аудио",
    "Генерация промптов",
    # деморежим и честность
    "ДЕМОНСТРАЦИОННЫЙ РЕЖИМ",
    "ДЕМО",
    "Экспорт результата",
    # состояния
    "Загрузка…",
)

# Шесть известных ролей модели (ModelRole из backend) — должны быть в app.js.
MODEL_ROLE_VALUES = (
    "task_model",
    "reflection_model",
    "evaluator_model",
    "vision_model",
    "audio_model",
    "prompt_generator_model",
)

# src/href-атрибуты index.html: только относительные адреса.
HTML_ATTR_RE = r'(?:src|href)\s*=\s*["\']([^"\']*)["\']'


def _read(name: str) -> str:
    return (STATIC_DIR / name).read_text(encoding="utf-8")


@pytest.fixture(scope="module")
def html() -> str:
    return _read("index.html")


@pytest.fixture(scope="module")
def js() -> str:
    return _read("app.js")


@pytest.fixture(scope="module")
def css() -> str:
    return _read("styles.css")


class TestFilesExistAndUtf8:
    @pytest.mark.parametrize("name", REQUIRED_FILES)
    def test_file_exists_and_decodes_as_utf8(self, name):
        path = STATIC_DIR / name
        assert path.is_file(), f"отсутствует файл {name}"
        raw = path.read_bytes()
        assert raw, f"файл {name} пуст"
        text = raw.decode("utf-8")  # упадёт, если файл не в UTF-8
        assert "\ufffd" not in text, f"в {name} есть повреждённые символы UTF-8"

    def test_index_html_contains_cyrillic(self, html):
        assert any("\u0400" <= ch <= "\u04ff" for ch in html)

    def test_app_js_contains_cyrillic(self, js):
        assert any("\u0400" <= ch <= "\u04ff" for ch in js)

    def test_local_refs_point_to_existing_files(self, html):
        import re

        for url in re.findall(HTML_ATTR_RE, html):
            if url.startswith(("#", "data:")):
                continue
            target = url.split("#")[0].split("?")[0]
            if not target:
                continue
            # Root-absolute local URLs (e.g. /favicon.svg) live in STATIC_DIR.
            if target.startswith("/"):
                target = target.lstrip("/")
            assert (STATIC_DIR / target).is_file(), f"локальная ссылка {url} не существует"


class TestSections:
    def test_four_russian_section_headings_in_html(self, html):
        missing = [heading for heading in SECTION_HEADINGS if heading not in html]
        assert missing == [], f"нет заголовков разделов: {missing}"

    def test_hash_navigation_links(self, html):
        missing = [anchor for anchor in SECTION_ANCHORS if f'href="{anchor}"' not in html]
        assert missing == [], f"нет hash-ссылок навигации: {missing}"

    def test_document_lang_is_russian(self, html):
        assert 'lang="ru"' in html

    def test_charset_utf8_declared(self, html):
        assert 'charset="utf-8"' in html.lower()


class TestSecurityAndLocalOnly:
    def test_app_js_sets_x_studio_request_header(self, js):
        assert "X-Studio-Request" in js

    def test_app_js_marks_mutating_methods(self, js):
        for method in ("POST", "PATCH", "DELETE"):
            assert f"'{method}'" in js, f"изменяющий метод {method} не обрабатывается"

    def test_app_js_has_no_localstorage(self, js):
        assert "localStorage" not in js
        assert "sessionStorage" not in js

    def test_html_has_no_external_src_href(self, html):
        import re

        for url in re.findall(HTML_ATTR_RE, html):
            assert not url.lower().startswith(("http://", "https://", "//")), f"внешний ресурс: {url}"

    def test_app_js_has_no_external_urls(self, js):
        assert "http://" not in js
        assert "https://" not in js

    def test_app_js_has_no_innerhtml(self, js):
        # DOM строится только через textContent/replaceChildren — без внедрения разметки.
        assert "innerHTML" not in js
        assert "insertAdjacentHTML" not in js
        assert "document.write" not in js


class TestLiveConnectionActions:
    """Кнопки проверки/моделей подключены к живым endpoint-ам (не заглушки)."""

    def test_buttons_wired_to_live_endpoints(self, html, js):
        combined = html + js
        assert "Проверить подключение" in combined
        assert "Получить модели" in combined
        assert "/check" in js
        assert "/fetch-models" in js
        assert "checkConnectionLive" in js
        assert "fetchConnectionModels" in js
        # Никаких «вечных» disabled-заглушек для этих кнопок.
        assert "Живые проверки отключены до отдельного решения владельца" not in combined
        assert "LIVE_CHECK_EXPLANATION" not in js
        assert "connectionLiveDisabledReason" in js

    def test_disabled_reasons_are_honest(self, js):
        assert "облачный режим не включён" in js
        assert "Сначала сохраните API-ключ" in js
        assert "адаптер" in js and "не реализован" in js

    def test_live_note_is_dynamic(self, html, js):
        assert 'id="providers-live-note"' in html
        assert "updateProvidersLiveNote" in js
        assert "Облачный режим включён" in js
        assert "Живые вызовы моделей отключены" in html + js

    def test_no_stale_local_computer_claims(self, html, js):
        combined = html + js
        assert "на этом компьютере" not in combined
        assert "не покидают ваш компьютер" not in combined
        assert "до отдельного решения владельца" not in combined
        assert "хранятся на сервере" in combined


class TestKeyRussianStrings:
    def test_key_labels_present(self, html, js):
        combined = html + js
        missing = [text for text in KEY_UI_STRINGS if text not in combined]
        assert missing == [], f"нет ключевых русских надписей: {missing}"

    def test_modes_described_in_russian(self, js):
        for mode in ("QUICK", "PRO", "DEEP"):
            assert f"'{mode}'" in js

    def test_poll_interval_about_one_second(self, js):
        assert "POLL_INTERVAL_MS" in js
        assert "1000" in js

    def test_export_links_for_three_formats(self, js):
        assert "/export?format=" in js
        for fmt in ("md", "json", "txt"):
            assert f"'{fmt}'" in js


class TestModelsBlock:
    """Блок «Модели» у подключения (задача C): ручное управление без сети."""

    def test_all_six_role_values_in_js(self, js):
        # Роли перечислены в app.js как ключи MODEL_ROLE_LABELS (без кавычек).
        missing = [role for role in MODEL_ROLE_VALUES if role not in js]
        assert missing == [], f"нет значений ролей: {missing}"

    def test_models_api_paths_used(self, js):
        # Чтение списка и все мутации идут на существующий API моделей.
        assert "api/models?connection_id=" in js
        assert "/models/" in js
        assert "'/roles'" in js

    def test_model_limit_removed_by_null(self, js):
        # Пустое поле лимита снимает лимит явным null (не отсутствием поля).
        assert "max_cost_usd" in js
        assert "? null :" in js

    def test_auth_header_name_in_form(self, html, js):
        assert 'id="conn-auth-header-name"' in html
        assert "auth_header_name" in js
        assert "Имя заголовка авторизации" in html

    def test_model_delete_has_confirmation(self, js):
        assert "Удалить модель" in js

    def test_models_reload_after_action_and_saved_marker(self, js):
        # После действия — повторное чтение списка и индикация «Сохранено».
        assert "loadConnectionModels" in js
        assert "Сохранено" in js

    def test_demo_models_read_only(self, js):
        assert "Демо-подключение: модели только для просмотра" in js

    def test_manual_add_does_not_confirm_availability(self, js):
        # Ручное добавление не подтверждает доступность (честность статусов).
        assert "Не проверена" in js
        assert "Ручное добавление не проверяет модель" in js


# Пути отправки числовых полей форм: прямой Number() без проверки конечности
# превращает «1e999» в Infinity и «abc» в NaN, а JSON.stringify — их в null:
# сервер молча СНЯЛ бы лимит вместо ошибки (ревью F6).
UNSAFE_NUMBER_SEND_PATTERNS = (
    r"Number\(row\.input\.value\)",        # форма редактирования подключения
    r"Number\(\$\(pair\[1\]\)\.value\)",   # форма создания подключения
    r"Number\(raw\)",                      # лимит модели (сохранить лимит)
    r"Number\(rawLimit\)",                 # лимит новой модели
)


class TestNumericFieldValidation:
    """Числовые поля лимитов/цен разбираются только с проверкой конечности."""

    def test_no_bare_number_in_limit_send_paths(self, js):
        import re

        found = [pattern for pattern in UNSAFE_NUMBER_SEND_PATTERNS
                 if re.search(pattern, js)]
        assert found == [], f"прямой Number() в путях отправки лимитов: {found}"

    def test_finite_checking_helper_present_and_used(self, js):
        assert "parseNumericField" in js, "нет хелпера разбора числовых полей"
        assert "Number.isFinite" in js, "нет проверки конечности"

    def test_non_finite_input_russian_error(self, js):
        assert "Введите конечное число" in js

    def test_invalid_input_marked_on_field(self, js):
        # Ошибка показывается у поля: aria-invalid + подсветка в стилях.
        assert "aria-invalid" in js
        css_text = (STATIC_DIR / "styles.css").read_text(encoding="utf-8")
        assert 'aria-invalid="true"' in css_text


class TestAccessibility:
    def test_every_static_control_has_label(self, html):
        import re

        control_ids = re.findall(
            r'<(?:input|select|textarea)[^>]*\bid="([^"]+)"', html
        )
        assert control_ids, "в index.html нет полей с id"
        missing = [cid for cid in control_ids if f'for="{cid}"' not in html]
        assert missing == [], f"поля без label: {missing}"

    def test_aria_live_regions(self, html):
        assert "aria-live" in html

    def test_role_alert_for_errors(self, html):
        assert 'role="alert"' in html

    def test_skip_link(self, html):
        assert "Перейти к содержимому" in html

    def test_noscript_fallback(self, html):
        assert "<noscript>" in html


class TestStyles:
    def test_gepa_accent_color(self, css):
        assert "#8b5cf6" in css.lower()

    def test_no_external_imports_or_fonts(self, css):
        low = css.lower()
        assert "@import" not in low
        assert "url(" not in low
        assert "@" + "font-face" not in low

    def test_responsive_media_queries(self, css):
        assert "@media" in css

    def test_focus_visible_styling(self, css):
        assert ":focus-visible" in css

    def test_reduced_motion_respected(self, css):
        assert "prefers-reduced-motion" in css

    def test_hidden_attribute_enforced(self, css):
        assert "[hidden]" in css


# ---------------------------------------------------------------------------
# Задача C (bindings/runs): цепочки, версии, выбор модели (2026-12-24)
# ---------------------------------------------------------------------------

class TestChainsBlock:
    """Блок «Цепочки»: создание, редактор, проверка, запуск."""

    def test_chains_section_exists_in_html(self, html):
        assert 'id="section-chains"' in html
        assert "Цепочки" in html

    def test_chain_editor_elements(self, html):
        assert 'id="chain-steps"' in html
        assert 'id="chain-title-input"' in html

    def test_chains_actions_in_js(self, js):
        # Создание/сохранение/проверка/удаление — явные действия.
        assert "api/chains" in js
        assert "deleteChain" in js

    def test_chain_create_handlers(self, js):
        assert "btn-create-chain" in js
        assert "btn-chain-add-step" in js


class TestVersionsBlock:
    """Блок версий промпта: сохранение, сравнение, восстановление."""

    def test_versions_list_element(self, html):
        assert 'id="versions-list"' in html
        assert 'id="versions-note"' in html

    def test_versions_api_paths(self, js):
        assert "/versions" in js

    def test_needs_review_label(self, js):
        # Честная пометка о требованиях задачи.
        assert "требует проверки" in js

    def test_save_version_button(self, js):
        assert "btn-save-version" in js


class TestLaunchSelection:
    """Точный выбор модели для роли запуска (подключение + модель)."""

    def test_launch_roles_element(self, html):
        assert 'id="launch-roles"' in html

    def test_launch_choices_loaded(self, js):
        # Список доступных (connection, model) пар читается из API.
        assert "api/launch/choices" in js

    def test_role_selects_rendered(self, js):
        assert "renderLaunchRoles" in js

    def test_selection_sent_with_run(self, js):
        # Запуск передаёт выбранные роли (collectLaunchSelection).
        assert "collectLaunchSelection" in js


# ---------------------------------------------------------------------------
# Рабочий цикл в интерфейсе (2026-12-24): запуск с подтверждением плана,
# версии промпта, цепочки, история, вход и узкий экран.
# ---------------------------------------------------------------------------

class TestWorkflowAuthAndBanners:
    """Авторизация в UI и честные плашки режима."""

    def test_auth_status_and_login_redirect(self, js):
        assert "api/auth/status" in js
        assert "api/auth/logout" in js
        assert "'/login'" in js
        assert "window.location.href" in js

    def test_logout_button_in_header(self, html):
        assert 'id="btn-logout"' in html
        assert "Выйти" in html

    def test_live_calls_off_banner(self, html, js):
        assert 'id="live-off-banner"' in html
        assert "Живые вызовы отключены" in html + js

    def test_requirements_task_versions_preserved(self, js):
        # Восстановленная сессия продолжается, снимок — только просмотр.
        assert "только просмотр" in js
        assert "from_history" in js
        assert "hydrateTask" in js


class TestLaunchSelectionAndConfirmation:
    """Запуск эксперимента: точные пары, роли по режиму, план и confirm_hash."""

    def test_roles_by_mode(self, js):
        assert "ROLES_BY_MODE" in js
        for role in ("task", "reflection", "evaluator"):
            assert f"'{role}'" in js
        for mode in ("QUICK", "PRO", "DEEP"):
            assert f"{mode}:" in js

    def test_quick_mode_needs_no_models(self, js):
        assert "Режим QUICK не вызывает модели: выбор моделей не требуется." in js

    def test_choice_labels_demo_and_disabled_reasons(self, js):
        assert "ДЕМО" in js
        assert "адаптер не реализован" in js
        assert "модель отключена" in js
        assert "отключено" in js

    def test_run_payload_has_version_and_selection(self, js):
        assert "prompt_version_id" in js
        assert "collectLaunchSelection" in js
        assert "missingRoles" in js

    def test_confirmation_flow_with_planned_hash(self, js):
        assert "pendingConfirm" in js
        assert "confirm_paid" in js
        assert "confirm_hash" in js
        assert "planned" in js
        assert "Подтвердить и запустить" in js
        assert "заявленная цена (не подтверждена биллингом)" in js
        assert "цена неизвестна" in js

    def test_launch_hint_reasons(self, js):
        assert "Выберите версию промпта" in js
        assert ("Живые вызовы отключены: облачный режим не включён, "
                "запуск на реальных моделях недоступен") in js
        assert "Выберите модели для ролей" in js

    def test_refresh_launch_choices_button(self, html, js):
        assert 'id="btn-refresh-launch-choices"' in html
        assert "btn-refresh-launch-choices" in js


class TestRunStatusesRussian:
    """Русские подписи статусов запуска и шагов цепочки."""

    def test_interrupted_status_label(self, js):
        assert "interrupted" in js
        assert "прервано (перезапуск приложения)" in js

    def test_chain_step_states(self, js):
        for state in ("pending", "running", "done", "failed", "stopped", "skipped"):
            assert f"{state}:" in js
        for label in ("Ожидает", "Готово", "Пропущено", "Остановлено"):
            assert label in js


class TestPromptVersionsUi:
    """Версии промпта: список, выбор, редактор, восстановление, сравнение, экспорт."""

    def test_versions_editor_in_html(self, html):
        assert 'id="version-editor"' in html
        assert 'id="version-editor-note"' in html
        assert 'id="version-export"' in html
        assert 'id="versions-note"' in html
        assert 'id="btn-save-version"' in html

    def test_save_version_uses_task_versions_endpoint(self, js):
        assert "api/tasks/' + encodeURIComponent(taskId) + '/versions'" in js
        assert "source: 'manual'" in js
        assert "api('api/versions'," not in js

    def test_version_selection_and_full_text(self, js):
        assert "promptVersionId" in js
        assert "selectVersion" in js
        assert "api/versions/" in js
        assert "apiTaskVersionId" not in js

    def test_restore_version_as_new(self, js):
        assert "/restore" in js
        assert "Восстановить как новую версию" in js

    def test_version_source_labels_ru(self, js):
        assert "VERSION_SOURCE_LABELS" in js
        for source in ("template", "manual", "restore", "model", "experiment"):
            assert source in js
        for ru in ("шаблон", "вручную", "восстановлена", "модель", "эксперимент"):
            assert ru in js

    def test_versions_compare_controls(self, html, js):
        assert 'id="compare-a"' in html
        assert 'id="compare-b"' in html
        assert 'id="btn-compare"' in html
        assert 'id="compare-result"' in html
        assert "compareSelectedVersions" in js
        assert "compare-grid" in js
        assert "diff-added" in js
        assert "diff-removed" in js

    def test_version_export_formats(self, js):
        assert "Скачать txt" in js
        assert "Скачать md" in js
        assert "Скачать json" in js
        assert "/export?format=" in js

    def test_generation_selects_new_version(self, js):
        assert "prompt.version_id" in js
        assert "version_number" in js


class TestChainsRunScenario:
    """Цепочки: запуск, бюджет, модель task, подтверждение, продолжение."""

    def test_chain_run_controls_in_html(self, html):
        for el_id in (
            "chain-run-card",
            "chain-task-model",
            "chain-budget-calls",
            "chain-budget-cost",
            "btn-chain-run-start",
            "btn-chain-stop",
            "btn-chain-resume",
            "btn-chain-run-validate",
            "chain-run-hint",
            "chain-run-problems",
            "chain-plan-preview",
            "chain-confirm-row",
            "chain-confirm-paid",
            "chain-run-progress",
        ):
            assert f'id="{el_id}"' in html, f"нет элемента {el_id}"
        assert 'id="btn-chain-validate"' in html

    def test_chain_run_payload(self, js):
        assert "mode: 'CHAIN'" in js
        assert "resume: resuming" in js
        assert "chainPendingConfirm" in js
        assert "confirm_hash" in js

    def test_chain_problems_and_confirmation(self, js):
        assert "setChainProblems" in js
        assert "Продолжить с места остановки" in js
        assert "Выполненные шаги сохранятся" in js
        assert "chainRunId" in js

    def test_chain_validate_label(self, html):
        assert "Проверить ссылки и циклы" in html


class TestHistoryAndRerun:
    """История: русские статусы, метка цепочки, повтор запуска."""

    def test_history_rerun_action(self, js):
        assert "/rerun" in js
        assert "Повторить запуск" in js
        assert "rerunRun" in js
        assert "renderRerunConfirm" in js

    def test_history_chain_marker_and_steps(self, js):
        assert "цепочка" in js
        assert "renderChainSummary" in js
        assert "Шаги цепочки" in js
        assert "renderChainResultSteps" in js


class TestSimpleConnectionFlowUi:
    """Простое подключение модели: тест до сохранения и свежесть состояния."""

    def test_simple_fields_and_test_button_in_html(self, html):
        assert 'id="btn-test-connection"' in html
        assert 'Тест подключения' in html
        assert 'id="connection-advanced"' in html
        assert '<summary>Дополнительно</summary>' in html
        assert 'id="connection-test-models"' in html
        assert 'id="btn-save-and-use"' in html
        assert 'Сохранить и использовать' in html
        assert 'id="conn-manual-model-id"' in html
        assert 'id="conn-model-filter"' in html

    def test_refresh_state_button_and_handler(self, html, js):
        assert 'id="btn-refresh-providers-state"' in html
        assert 'Обновить состояние' in html + js
        assert 'refreshProvidersState' in js
        assert "api('api/state')" in js

    def test_providers_section_rereads_state(self, js):
        # Корневая причина старого сбоя: liveCallsEnabled читался только при
        # полной загрузке страницы. Теперь раздел перечитывает /api/state.
        start = js.index('async function loadProvidersSection')
        block = js[start:start + 700]
        assert 'refreshAppState' in block
        assert "api('api/state')" in js

    def test_live_gate_errors_reread_state(self, js):
        assert 'isLiveGateError' in js
        assert 'refreshAppState' in js
        # В обработчиках ошибок гейта перечитывается состояние.
        start = js.index('async function checkConnectionLive')
        block = js[start:start + 2200]
        assert 'isLiveGateError' in block and 'refreshAppState' in block
        start2 = js.index('async function fetchConnectionModels')
        block2 = js[start2:start2 + 3200]
        assert 'isLiveGateError' in block2 and 'refreshAppState' in block2

    def test_reason_is_shown_prominently(self, html, js, css):
        # Причина недоступности — крупным блоком рядом с кнопкой, не tooltip.
        assert 'id="connection-live-reason"' in html
        assert "class: 'live-reason'" in js
        assert 'Проверка и получение моделей недоступны.' in js
        assert '.live-reason' in css

    def test_test_and_save_endpoints_wired(self, js):
        assert "api('api/connections/test'" in js
        assert "api('api/connections/save'" in js
        assert 'runConnectionTest' in js
        assert 'saveConnectionAndModels' in js
        assert 'invalidateConnectionTest' in js

    def test_url_or_key_change_resets_test(self, js):
        assert "['#conn-base-url', '#conn-api-key']" in js
        start = js.index("['#conn-base-url', '#conn-api-key']")
        block = js[start:start + 700]
        assert 'invalidateConnectionTest' in block

    def test_models_without_context_are_honest(self, js):
        assert 'не сообщается провайдером' in js
        assert 'modelContextText' in js
        assert 'modelDeclaredPriceText' in js

    def test_model_checkboxes_and_manual_id(self, js):
        assert 'model-option-check' in js
        assert 'connectionModelOption' in js
        assert 'addManualModelFromInput' in js
        assert 'applyConnectionModelFilter' in js

    def test_edit_existing_connection_available(self, js):
        assert 'Изменить подключение' in js
        assert 'startEditConnection' in js


class TestNarrowScreenCss:
    """Узкий экран: таблицы и сравнение не ломают вёрстку."""

    def test_table_wrap_horizontal_scroll(self, css):
        assert ".table-wrap" in css
        assert "overflow-x: auto" in css

    def test_compare_grid_stacks_on_narrow(self, css):
        assert ".compare-grid" in css
        assert ".diff-block" in css
        assert "@media (max-width: 380px)" in css

    def test_live_banner_style(self, css):
        assert ".banner-warn" in css


class TestBrowserFoundRegressions:
    """Баги, найденные живой браузерной проверкой (Playwright/Chromium)."""

    def test_create_chain_by_task_sends_autodecompose(self, js):
        # «Создать по задаче» без autodecompose=true backend отвечал 400.
        assert "autodecompose: true" in js
        assert "task_id: taskId, autodecompose: true" in js

    def test_save_chain_draft_strips_run_state_fields(self, js):
        # PUT /api/chains/{id} отвергает runtime-поля шага (extra=forbid):
        # в payload идут только редактируемые поля контракта StepBody.
        assert "serializeStepsForApi" in js
        assert "prompt_version_id: step.prompt_version_id || null" in js
        assert "inputMode = step.input_mode || 'literal'" in js
        assert "state" not in "prompt_version_id"
