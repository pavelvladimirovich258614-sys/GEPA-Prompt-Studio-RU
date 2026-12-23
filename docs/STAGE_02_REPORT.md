# STAGE_02_REPORT.md — Отчёт по ЭТАПУ 2

**Проект:** GEPA-Prompt-Studio-RU
**ЭТАП:** 2 — Подключение облачных моделей и расширение мультимодальной архитектуры
**Владелец:** Павел Новопольцев
**Дата:** 2026-12-23
**Исполнитель:** AI-агент (Mistral Vibe)
**Рабочая директория:** `D:\GEPA-Prompt-Studio-RU`

---

## 1. Восстановление контекста

| Проверка | Результат | Статус |
|----------|-----------|--------|
| Git status / история | Чисто, 1 коммит ЭТАПА 1 на месте | PASS |
| Версия GEPA | 0.1.4 (не переустанавливалась) | PASS |
| Повторный прогон тестов ЭТАПА 1 | 43/43 passed | PASS |
| Окружение | `.venv` сохранено, ничего не переустановлено | PASS |

Результаты ЭТАПА 1 не потеряны: все 43 теста, документация и коммит на месте.

---

## 2. Расширение концепции (мультимодальность)

Задокументированы 22 категории задач (текст, код, агенты, SKILL.md, цепочки, маркетинг, сайты, SEO, GEO, аналитика, исследования, презентации, фото- и видеогенерация, обратный промпт-инжиниринг, раскадровка, музыка, голос/звук) — см. [MULTIMODAL_RESEARCH.md](MULTIMODAL_RESEARCH.md) §1 и [ARCHITECTURE.md](ARCHITECTURE.md).

**Принцип:** поддержка форматов определяется возможностями подключённого провайдера (`CapabilitySet`: declared/verified), а не заявлениями. Статус **PASS** (архитектура задокументирована; реальная мультимодальная генерация на этом этапе не выполнялась и не заявляется).

---

## 3. Исследование дополнительных технологий

Исследованы 10+ технологий через 3 параллельных исследовательских агента (только web_search, без клонирования/установки/скачивания весов):

| Технология | Лицензия | Релевантность |
|------------|----------|---------------|
| TIDE (T2V) | MIT ✅ | высокая — методики оптимизации видеопромптов |
| Wan2.2 Prompt Extension | Apache 2.0 (код+веса) ✅ | высокая |
| MiniMax H3 Skills | Community License ⚠️ (веса);skills — не подтверждена | высокая, с оговорками |
| Qwen-Image prompt_rewrite | Apache 2.0 ✅ (оригинал); 2.1 — требует перепроверки ⚠️ | высокая |
| Reverse Prompt / ARPO (arXiv 2503.19937) | не подтверждена | высокая (методики) |
| VisualPrompter | **лицензии нет** ❌ | средняя; код использовать нельзя |
| JoyCaption | Apache-2.0 ✅ (код); веса ⚠️ | высокая |
| CLIP Interrogator | MIT ✅ | высокая |
| awesome-image-video-prompts | GPL-3.0 ⚠️ copyleft | высокая, как источник идей |
| Microsoft POML | MIT ✅ | средняя (инфраструктура) |
| GEPA Agent Skill + MCP Adapter | MIT ✅ | максимальная (ядро) |

**Документы:** [MULTIMODAL_RESEARCH.md](MULTIMODAL_RESEARCH.md) + сырые материалы в `docs/research/` (3 файла). Неподтверждённые факты явно помечены. Статус **PASS**.

---

## 4. Provider Manager — реализация

**Код:** `src/gepa_studio/` (~2000 строк, 12 модулей).

| Требование | Реализация | Статус |
|------------|------------|--------|
| 6 ролей (task/reflection/evaluator/vision/audio/prompt_generator) | `ModelRole` + независимое назначение через env | PASS |
| 9 модальностей на провайдера | `CapabilitySet` (declared/verified раздельно) | PASS |
| Роли не привязаны к одному провайдеру | Проверено тестом `test_roles_are_independent` | PASS |
| OpenAI-compatible адаптер | `OpenAICompatibleProvider` (sync+async) | PASS |
| base_url / model_id | Параметры + env-переопределение | PASS |
| Подключение через env | `GEPA_STUDIO_PROVIDER_*` | PASS |
| Асинхронный режим | `achat()` на AsyncOpenAI | PASS |
| Таймауты и управляемые повторы | `timeout_seconds`, tenacity (retry только 429/5xx/timeout; 401/403 — никогда) | PASS |
| Обработка ошибок и лимитов API | Иерархия `ProviderError` (auth/rate_limit/server/timeout/modality) | PASS |
| Учёт токенов и расходов | `CostTracker` + `UsageRecord`; при неизвестной цене cost=None (цены не выдумываются) | PASS |
| Проверка модальностей | `require_modality()` | PASS |
| Будущие провайдеры | 10 в каталоге; GigaChat/YandexGPT — `custom_required`, статус всегда NOT CONFIGURED | PASS (честно) |
| Фиктивной поддержки нет | Все провайдеры без ключей — NOT CONFIGURED | PASS |

**Матрица:** [PROVIDER_MATRIX.md](PROVIDER_MATRIX.md).

---

## 5. Зависимости

| Пакет | Версия | Обоснование |
|-------|--------|-------------|
| openai | **2.54.0** (зафиксирована) | Последняя стабильная 2.x. Ветка 3.x убрала certifi (задокументированный риск TLS-проблем) — осознанно не используется. Известных критических уязвимостей в 2.54.0 не выявлено. |
| tenacity | **9.2.1** (зафиксирована) | GEPA требует >=8.0.0 — совместимо. Управляемые повторы. |
| litellm | **НЕ установлен** | Не нужен: GEPA 0.1.4 принимает callable LM (протоколы `LanguageModel`/`ChatCompletionCallable` — проверено чтением исходников установленного пакета). Provider Manager подключается через `gepa_bridge` напрямую. Тяжёлое дерево зависимостей и проблемы wheels litellm на Windows (отмечены в самом pyproject GEPA) избегнуты. |

Бесконтрольных обновлений не было: версии pinned в `pyproject.toml`. Статус **PASS**.

---

## 6. Мультимодальные профили

`ModelProfileRegistry` спроектирован и реализован (`src/gepa_studio/profiles/`): все требуемые поля (id модели, назначение, входы, формат промпта, языки, правила композиции/движения, параметры, ограничения, negative prompt, docs-ссылки, дата, версия). Созданы 7 профилей-заготовок — **все со статусом STUB** (честно: не проверены по документации, не являются заявлениями о поддержке). Полноценная генерация фото/видео не реализовывалась. Документ: [MODEL_PROFILES.md](MODEL_PROFILES.md). Статус **PASS** (архитектура + заготовки).

---

## 7. Стратегии интеграции GEPA

`src/gepa_studio/strategies.py`: QUICK / PRO / DEEP с явными правилами:
- разделение **оценки текста промпта** (PRO) и **оценки результата выполнения** (DEEP);
- заявление «промпт улучшен экспериментально» разрешено только в DEEP при сравнении реальных результатов;
- генерация видео/изображений требует подтверждения бюджета (DEEP, `require_budget_confirmation=True`).

Статус **PASS** (архитектура; покрыто тестами).

---

## 8. Тестирование

### Автономные тесты (без платных вызовов)

**99/99 passed** (1.6 с):
- 43 теста ЭТАПА 1 — сохранены и проходят;
- 56 новых: статусы провайдеров, строительство из env, назначение ролей, модальности, учёт расходов, бюджеты, инъекция ошибок (429/401/500/timeout), GEPA bridge, профили, стратегии.

### Сквозной mock-прогон GEPA через Provider Manager (ключевое доказательство)

Реальный запуск `gepa.optimize_anything`, где reflection_model — наш `MockProvider` через `gepa_bridge`:
- GEPA **создал нового кандидата** (2 кандидата: seed + предложенный);
- score вырос **0.0 → 1.0**;
- вызовы reflection модели **учтены** (metering, стоимость посчитана);
- бюджет провайдера **сработал**: при `max_calls=1` траты остановились.

**Задокументированное поведение GEPA 0.1.4 (важно для аудита):** при исчерпании бюджета провайдера GEPA **перехватывает** ошибку reflection LM и продолжает цикл без новых кандидатов — исключение наружу не пробрасывается, но траты прекращаются. Покрыто тестом `test_gepa_run_respects_provider_budget`.

### Найденные и исправленные дефекты в ходе этапа
1. **Deadlock в CostTracker** (не-рекурсивный Lock + вложенный захват при проверке бюджета) — исправлено на RLock; обнаружен зависанием тестового прогона.
2. Неверное ожидание в тесте бюджета (см. поведение GEPA выше) — тест переписан подverified-поведение.

### Живой тест с облачным провайдером
**PENDING.** Требует: (1) выбора провайдера владельцем, (2) самостоятельного добавления API-ключа владельцем в локальный `.env`, (3) согласования расходов. Ключи в чате не запрашивались. План живого теста подготовлен (см. §10).

---

## 9. Критерии приёмки ЭТАПА 2

| # | Критерий | Статус |
|---|----------|--------|
| 1 | Старые тесты проходят | PASS (43/43) |
| 2 | Provider Manager реализован | PASS |
| 3 | Автономные тесты проходят | PASS (99/99) |
| 4 | Реестр возможностей моделей спроектирован | PASS (CapabilitySet + Model Profile Registry) |
| 5 | Мультимодальная архитектура документирована | PASS |
| 6 | Исследования и лицензии проверены | PASS (с явными пометками неподтверждённого) |
| 7 | Ограничения расходов предусмотрены | PASS (бюджеты реализованы и проверены) |
| 8 | Живой тест выполнен только после согласования | PASS (не выполнен — согласования ещё нет; запрашивается у владельца) |
| 9 | Все статусы отражают фактические результаты | PASS (NOT CONFIGURED/CONFIGURED/STUB/PENDING Used честно) |

---

## 10. План живого теста (после выбора провайдера и ключа)

1. Провайдер: выбирается владельцем (рекомендация — **DeepSeek**: OpenAI-compatible, низкая цена, declared-цены есть в каталоге).
2. Владелец сам добавляет `GEPA_STUDIO_PROVIDER_<NAME>_API_KEY` в `D:\GEPA-Prompt-Studio-RU\.env` (файл в .gitignore).
3. Назначение ролей: `GEPA_STUDIO_ROLE_TASK_MODEL` и `GEPA_STUDIO_ROLE_REFLECTION_MODEL` (могут быть одной моделью для минимального теста).
4. Параметры теста: seed-промпт; 3–5 тестовых заданий; функция оценки (substring/keyword); `max_metric_calls=10`; бюджет `max_cost_usd` (согласуется, рекомендация ≤ 0.50 $); таймаут 60 с; max_retries=3.
5. Фиксация: исходный vs новый промпт, scores, число кандидатов, диагностика ошибок, сохранение результатов (`run_dir`), итоговая стоимость из CostTracker.
6. Честная фиксация результата: если оптимизация не улучшила результат — так и будет записано. Успешный импорт не будет выдан за успешную оптимизацию.
7. После живого вызова провайдер получит статус TESTED (только фактически).

---

## 11. Ограничения этапа (соблюдены)

Веб-интерфейс, Telegram-бот, серверы, Docker, локальные модели и веса — не создавались/не запускались/не скачивались. Другие проекты не изменялись. Секреты в Git не попадали (проверьте: `.env` отсутствует, только `.env.example`). Платных вызовов не было.

---

## 12. Состав поставки ЭТАПА 2

```
src/gepa_studio/           12 модулей: types, errors, pricing, registry,
                            gepa_bridge, strategies, providers/{base,openai_compatible,mock},
                            profiles/{base,registry,stubs}
tests/                     +4 файла (conftest, provider_manager, profiles_and_strategies,
                            gepa_integration_mock); всего 99 тестов
docs/                      + MULTIMODAL_RESEARCH.md, PROVIDER_MATRIX.md,
                            MODEL_PROFILES.md, STAGE_02_REPORT.md, research/ (3 файла);
                            обновлены README.md, AGENTS.md, ARCHITECTURE.md,
                            PROJECT_ROADMAP.md, .env.example, pyproject.toml
Git:                       коммит «Stage 2: Provider Manager, multimodal architecture, research»
```

**ЭТАП 2 завершён в части реализации и автономной проверки. Живой тест — после выбора провайдера владельцем.**

---

# REVISION 2 (2026-12-23) — аудит и перестройка по новым требованиям владельца

**Контекст:** владелец отложил живой тест до реализации UI-раздела, ключи сейчас не предоставляются; `.env` остаётся dev/server-конфигурацией. Проведён аудит Provider Manager / Model Registry / Custom API Provider и внесены архитектурные изменения.

## Изменения rev. 2

| # | Требование владельца | Реализация | Статус |
|---|----------------------|------------|--------|
| 1 | 13 готовых провайдеров с предустановленными Base URL и auth | Каталог расширен: + Anthropic (x-api-key + anthropic-version), + Gemini (OpenAI-compat endpoint), + Groq; auth styles bearer/x_api_key/custom_header/none; runtime `register_provider()` | PASS |
| 2 | Custom API Provider — полноценный механизм, не env-overrides | `ConnectionStore` (CRUD, unlimited, независимые объекты) + `factory.build_provider()`; полный набор параметров (название, ключ, Base URL, Model ID, auth, заголовки, temperature, max_tokens, context_window, timeout, retry, capabilities, лимиты, declared-цены) | PASS |
| 3 | Управление моделями | `ModelRegistry`: несколько провайдеров/ключей/моделей на ключ, ручной Model ID, импорт через GET /models, enable/disable, primary, роли, per-model лимиты, доступность UNKNOWN до проверки | PASS |
| 4 | Запрет авто-переключения на платные резервные модели | `FailoverPolicy` (default deny; платный failover только с `approved_by_user=True`) | PASS |
| 5 | Безопасное хранение ключей, без localStorage | `SecretStore` протокол + `FileSecretStore`; ключи отдельно от конфигов, gitignored, не в логах/отчётах; list-view без секретов (тест) | PARTIAL — файл без шифрования at rest; DPAPI/keyring backend следующим шагом через тот же протокол |
| 6 | Бюджет: все вызовы, pre-check, unknown-cost не бесплатный, честность лимита | `preflight()` с резервированием до отправки; unknown-cost default **block**; учёт `attempts` (retries) и auxiliary; пер-вызов cap; задокументировано: гарантированный жёсткий лимит при in-flight/параллельных запросах невозможен | PASS (с задокументированным ограничением) |
| 7 | UI-раздел «ИИ-провайдеры и модели» (архитектура) | `docs/UI_PROVIDERS_SECTION.md`: карточки, подключение, проверка, модели, роли, Custom API, расходы, лимиты, статусы, русские ошибки, правила безопасности ключей | PASS (документ); код UI — отдельный будущий этап |
| 8 | Сохранение согласованных технологий | GEPA (ядро), TIDE, Qwen-VL, MiniMax, Wan, POML — сохранены в MULTIMODAL_RESEARCH.md; модульность не нарушена (новые модули подключаются через протоколы/реестры) | PASS |
| 9 | Живые тесты сейчас не проводить | Не проводились; `scripts/live_test_gepa.py` сохранён для будущего запуска через UI | PASS |

## Изменение семантики двух прежних тестов (честное раскрытие)

По новым требованиям владельца бюджет стал строже, поэтому 2 теста rev. 1 изменены (остальные 102 прежних теста — без изменений):
1. `test_unknown_price_cost_is_none` — теперь проверяет, что unknown-cost по умолчанию **блокируется** (UnknownCostError), а при явном `unknown_cost_policy="allow"` разрешён с cost=None.
2. `test_budget_max_cost_enforced` — теперь проверяет **pre-flight** блокировку ДО отправки (раньше первый вызов проходил, блокировался второй); добавлен `test_budget_max_cost_enforced_after_spend` для накопленного spend.

## Тесты после rev. 2

**155 passed** (43 ЭТАПА 1 + 112 ЭТАПА 2), включая новые: CRUD подключений, изменение/удаление, несколько моделей на ключ, несколько подключений одного провайдера, безопасное хранение секретов, контроль бюджета (pre-flight/reservations/unknown-cost/attempts), регистрация новых провайдеров, failover-lock, Custom API factory.

## Статусы на конец rev. 2 (по требованию владельца)

- Автономное ядро GEPA — **PASS**
- Mock-интеграция (сквозной прогон GEPA через Provider Manager) — **PASS**
- Облачный тест — **PENDING** (отложен владельцем до UI)
- Облачные провайдеры (все 13) — **NOT CONFIGURED**
- SecretStore — **PARTIAL** (см. выше)

---

# REVISION 3 (2026-12-23) — исправления по независимой проверке

**Контекст:** независимая проверка выявила случаи, не покрытые 155 зелёными тестами rev. 2. Все исправления проверены автономно (фиктивные ключи, подменённый HTTP-транспорт httpx.MockTransport, проектный temp-каталог на D:). Живых API-вызовов не было; UI и следующий этап не начинались; ключи не запрашивались.

## Таблица: замечание → исправление → проверка → статус

| # | Замечание | Исправление | Проверка | Статус |
|---|-----------|-------------|----------|--------|
| S1.1 | record() выбрасывал ДО сохранения — оплаченный запрос пропадал | record() сохраняет UsageRecord ПЕРВЫМ, затем выбрасывает | test_record_preserved_when_completion_limit_breached | PASS |
| S1.2 | Успех без usage записывался как 0 токенов/$0 | CostState CONFIRMED/ESTIMATED/UNKNOWN; missing usage → UNKNOWN, cost=None; UNKNOWN блокирует следующие платные вызовы | test_missing_usage_not_recorded_as_free, test_unknown_cost_blocks_following_paid_calls | PASS |
| S2.1 | list_models отправлял запрос при max_calls=0 | Единый preflight для генерации и auxiliary; max_calls считает только sent-вызовы | test_list_models_blocked_when_max_calls_zero | PASS |
| S2.2 | Внешний tracker отменял бюджет подключения | CostTracker.extra_budgets: run+connection+model применяются ОДНОВРЕМЕННО | test_combined_budgets_apply_simultaneously, test_external_tracker_does_not_cancel_connection_budget | PASS |
| S2.3 | policy="allow" обходил проверки токенов | Проверки calls/attempts/tokens идут ДО cost-check | test_allow_policy_does_not_bypass_token_limits | PASS |
| S2.4 | Не было preflight-проверки max_completion_tokens | Добавлена (по estimate) | test_preflight_checks_completion_tokens | PASS |
| S2.5 | Retry-попытки не проверялись | check_attempt() перед КАЖДОЙ попыткой; max_attempts | test_retry_attempts_checked_per_attempt | PASS |
| S2.6 | Гонки счётчиков при параллелизме | Единый RLock для records/reservations/attempts | test_parallel_calls_do_not_race_counters (4 потока × 20 вызовов) | PASS |
| S2.7 | NaN/negative/inf обходили проверки | Валидация в BudgetConfig.__post_init__, ConnectionConfig.validate, compute_cost_usd | test_invalid_limits_rejected, test_invalid_prices_yield_unknown_not_bypass | PASS |
| S3.1 | Ошибка _get_sync_client оставляла резерв занятым | require_configured fail-fast ДО preflight; все выходы после preflight освобождают резерв ровно один раз | test_reservation_released_on_client_creation_error, test_reservation_released_on_http_error | PASS |
| S3.2 | Двойное освобождение | release идемпотентен по сумме (max(0,...)); каждая ветка вызывает ровно один record/release | test_no_double_release | PASS |
| S3.3 | not-sent ≠ sent-unknown | UsageRecord.sent; not-sent → audit billable=False; sent-unknown → cost UNKNOWN (не бесплатно) | test_not_sent_vs_sent_unknown_distinguished, test_reservation_released_on_http_error | PASS |
| S3.4 | Отмена async-задачи | CancelledError перехватывается: резерв освобождается, sent-запрос записывается UNKNOWN | test_async_cancellation_releases_reservation | PASS |
| S4.1 | Произвольный Model ID наследовал цену модели по умолчанию | MODEL_PRICES: цена привязана к конкретному model_id; неизвестная → None → блок по умолчанию | test_arbitrary_model_does_not_inherit_default_price, test_unknown_price_model_blocked_by_default | PASS |
| S4.2 | Нет provenance цены | ModelPrice.source/declared_at; ProviderConfig.price_source/price_declared_at; declared ≠ verified billing | test_default_model_keeps_its_own_price_with_provenance, test_declared_price_is_not_verified_billing | PASS |
| S5.1 | ModelEntry.max_cost_usd не применялся | factory attaches model budget как extra_budget | test_model_budget_applied | PASS |
| S5.2 | Отключённая модель могла выполняться | build_provider(model_entry=...) запрещает disabled | test_disabled_model_execution_forbidden | PASS |
| S5.3 | context_window не использовался | Приблизительная pre-send проверка (~4 chars/token, явно помечена) | test_context_window_approximate_check | PASS (approximate, задокументировано) |
| S5.4 | Реестр не сохранялся между перезапусками | ModelRegistry.save/load (atomic; corrupted → raise) | test_registry_persistence_across_reopen, test_corrupted_registry_file_raises | PASS |
| S5.5 | Импорт GET /models подтверждал генерацию | Импорт оставляет availability=UNKNOWN | test_models_import_does_not_confirm_generation | PASS |
| S6.1 | Failover доверял внешнему fallback_is_paid | Сначала выбор конкретной модели, затем lookup её цены; unknown ≠ free; approval привязан к approved_model_id; source/disabled исключены | TestFailoverLock (11 тестов, API изменён — раскрыто) | PASS |
| S7.1 | auth=none без ключа блокировался | require_configured пропускает none; статус CONFIGURED без ключа | test_auth_none_works_without_any_key | PASS |
| S7.2 | Заголовки проверялись только через _build_headers | Auth-rewriting httpx transport; проверка НА ПРОВОДЕ через MockTransport для всех 4 стилей; placeholder ключа не утекает | test_build_provider_auth_styles (переписан), TestS7AuthNone | PASS |
| S8.1 | extra_headers с Authorization утекал в connections.json | Секретные заголовки → SecretStore (ссылки в конфиге); SECRET_HEADER_NAMES запрещены в extra_headers; неизвестные имена требуют явной отметки safe_header_names | test_secret_header_values_not_in_config_file, test_authorization_header_rejected_in_extra_headers, test_unknown_header_not_assumed_safe | PASS |
| S8.2 | _map_error включал исходный текст с секретами | sanitize.py: redact_text + sanitize_exception с обходом __cause__/__context__ | test_error_messages_redact_secrets, test_error_chain_redaction | PASS |
| S8.3 | FileSecretStore без шифрования | DpapiSecretStore (crypt32 через ctypes, CurrentUser); default на Windows; БЕЗ молчаливого fallback; смешение backend'ов запрещено | test_dpapi_roundtrip_with_fake_data, test_backend_mixing_refused | PASS (Windows); server mode — см. ограничения |
| S8.4 | Неатомарные записи; повреждённый файл → молча пустое хранилище | _atomic_write_json (tmp+os.replace); _read_json_strict бросает StoreCorruptedError | test_corrupted_secrets_file_raises_not_empty, test_corrupted_connections_file_raises, test_atomic_write_leaves_no_tmp_file | PASS |

## Изменение семантики прежних тестов (раскрыто)

По требованиям rev. 3 изменены ожидания в 6 прежних тестах (ничего не ослаблено — только ужесточено или адаптировано к новому API):
1. test_list_models_records_zero_cost_call — auxiliary-вызов теперь UNKNOWN/None, billable=False (было cost==0.0).
2. test_preflight_reserves_and_record_releases — UsageRecord требует явного cost_state=CONFIRMED.
3. test_secret_stored_separately / test_persistence_roundtrip — явный FileSecretStore (default на Windows теперь DPAPI; смешение backend'ов запрещено).
4. test_full_parameter_set — safe_header_names + secret_header_values (новые правила заголовков).
5. test_build_provider_auth_styles — переписан на проверку заголовков НА ПРОВОДЕ через MockTransport.
6. TestFailoverLock (6 тестов) — переписан под новый API request_failover(approved_model_id=...) с price lookup.

## Итог прогона

**208 passed** (7.0 s): 43 (ЭТАП 1) + 117 (ЭТАП 2 rev.1–2, с disclosed-изменениями) + **48 новых регрессионных тестов rev. 3** (tests/test_revision3.py) + перестроенные failover/auth-тесты.

## Оставшиеся ограничения (честно)

1. **Бюджет:** гарантированный жёсткий денежный лимит невозможен при in-flight/параллельных запросах и из-за биллинга провайдера; резервирования сужают окно превышения. Declared-цены не являются verified-billing; инвойс провайдера — конечная инстанция. Context-window проверка приблизительная (~4 chars/token).
2. **Секреты (server mode):** DPAPI привязан к Windows-пользователю; для серверного/multi-user развёртывания поддерживаемый способ — явно выбранный backend через протокол SecretStore (OS keyring / secrets manager). FileSecretStore — plaintext, только локальная dev/test. Миграция реальных ключей НЕ выполнялась; проверена только на фиктивных данных.
3. Auxiliary-вызовы (GET /models) объявлены non-billable — это declaration, не verified; если провайдер их биллит, инвойс превалирует.

---

# REVISION 4 (2026-12-24) — точечные исправления по повторной независимой проверке

**Контекст:** архитектор подтвердил прохождение 208 тестов rev. 3, но дополнительные автономные проверки воспроизвели 8 дефектов. Правило ревизии: сначала воспроизведение (падает на HEAD `1d8f6c55`), затем точечное исправление причины. Все проверки автономны (фиктивные ключи, httpx.MockTransport, проектный temp на D:). Живых API-вызовов не было; реальные секреты не читались; UI и следующий этап не начинались.

## Порядок работ (выполнен)

1. `tests/test_revision4.py` — 34 проверки-воспроизведения; на HEAD падали **27** (остальные 7 — тесты-хранители и один казусный, ставший значимым после фикса). Воспроизведение конкуренции — принудительное: `threading.Barrier(2)` / async-gate, а не подсчёт успешных запросов.
2. Точечные исправления (см. таблицу).
3. Полный прогон: **242 passed**.

## Таблица: замечание → воспроизведение → причина → исправление → тест

| # | Замечание | Воспроизведение (падало на HEAD) | Причина | Исправление | Тест | Статус |
|---|-----------|----------------------------------|---------|-------------|------|--------|
| R1 | Параллельные запросы обходят max_calls | 2 потока + общий tracker (max_calls=1) + Barrier(2): оба запроса дошли до транспорта, sent_call_count=2 | preflight проверял только ЗАВЕРШЁННЫЕ записи; незавершённые вызовы не резервировали место | preflight атомарно резервирует слот логического вызова + токенные лимиты (`Reservation`); проверки считают завершённые + находящиеся в работе; max_calls=1 → до транспорта доходит ровно один; семантика логического вызова и HTTP-попыток разделена (`logical_call_id`, attempts); sync и async | TestR1: 3 теста с Barrier(2)/async-gate (вызовы, токены, async) | PASS |
| R2 | Бюджеты подключений и моделей смешиваются | A(max_calls=1), B(max_calls=10), общий run-tracker: после вызова через A первый вызов через B получал BudgetExceededError; модельный лимит m1 блокировал m2 | extra_budgets применялись ко всем записям без области действия | Скоупы бюджетов: run — весь tracker; connection — только свой connection_id; model — только пара (connection_id, model_id). Проверки, резервы и HTTP-попытки учитывают принадлежность; бюджет применяется только к вызову своего скоупа; повторное добавление бюджета того же скоупа ЗАМЕНЯЕТ прежний (сборка без дублирования); внешний tracker не отменяет локальные бюджеты | TestR2: 3 теста (изоляция подключений, независимость моделей, отсутствие дублей) | PASS |
| R3 | Смена модели наследует чужую цену | chat(model="unknown-price-expensive") на провайдере с тарифом cheap: запрос уходил, стоимость считалась по cheap | Цена бралась из конфига подключения независимо от выбранной модели | (а) Экземпляр провайдера привязан к одной модели: несовпадающий override в chat/achat ЯВНО запрещён (ProviderError) — нельзя обойти и отключение/бюджет модели; (б) фабрика: тариф подключения действует только для его default_model; для другой модели — каталог MODEL_PRICES по (provider, model), иначе цена UNKNOWN → блок по умолчанию; (в) противоречие model vs model_entry → ValueError | TestR3: 7 тестов, вкл. проверку фактического Model ID в теле HTTP-запроса | PASS |
| R4A | UNKNOWN-политика не работала без денежного cap | BudgetConfig() (без max_cost_usd): ответ без usage → UNKNOWN, но следующий вызов уходил | Проверка прошлой неопределённости была внутри условия `max_cost_usd is not None` | Политика UNKNOWN применяется к следующим запросам/попыткам независимо от наличия cap: прошлые billable-UNKNOWN записи и in-flight неизвестные резервы делают проекцию невозможной → блок (default) | TestR4: test_past_unknown_blocks_next_call_even_without_cost_cap | PASS |
| R4B | Неопределённость стоимости первой retry-попытки исчезала | 500 → retry ok: attempts=2, ОДНА запись, CONFIRMED, has_unknown_cost=False | Записывался только итог логического вызова | Каждая отправленная HTTP-попытка записывается ОТДЕЛЬНО (sent-провал → UNKNOWN, никогда не бесплатно); успех последней попытки не стирает неопределённость предыдущих; перед КАЖДОЙ попыткой (вкл. повтор) check_attempt проверяет max_attempts И политику UNKNOWN: при default "block" повтор после sent-провала запрещён | TestR4: test_each_sent_attempt_is_recorded, test_retry_refused_after_unknown_attempt_under_block_policy | PASS |
| R5 | Повторное освобождение удаляет ЧУЖОЙ резерв | 2 резерва по $1 → release первого дважды → reserved=0 (ожидалось 1) | Резерв был СУММОЙ; max(0,...) не даёт идемпотентности | Резерв — уникальный идентификатор (`Reservation.id`); завершение (record) или освобождение конкретного резерва выполняется ровно один раз; повторное освобождение — no-op и не задевает другие; освобождение по сумме удалено (TypeError) | TestR5: 3 теста (одинаковые суммы, release-after-record, параллельные освобождения ×3) | PASS |
| R6 | Секрет остаётся в traceback | 400 с FAKE_CHAIN_SECRET в теле: str(exc) чист, но traceback.format_exception и logging.exception содержат ключ | `raise mapped from exc` сохранял неочищенную первопричину в цепочке | `raise mapped from None` во всех точках (chat/achat/list_models/alist_models): стандартный traceback и logging не раскрывают секреты через __cause__/__context__; сохранены тип ошибки, HTTP-статус и очищенная сводка цепочки в сообщении (sanitize_exception) | TestR6: 5 тестов (chat, auth 401, achat, list_models, alist_models; ключ + секретный заголовок; str/tb/logging) | PASS |
| R7 | Структурно повреждённый конфиг молча исчезает | `{"broken": {"id": "lost"}}` → _read_all() → {} → следующая запись перезаписывает файл | Фильтр `if isinstance(v, dict) and "name" in v` молча отбрасывал записи | Строгая структурная валидация ВСЕХ записей (типы, id==ключ, неизвестные поля, validate()); любое нарушение → StoreCorruptedError, хранилище не изменяется; ModelRegistry.load: сначала полная валидация в отдельный словарь, замена состояния только после успеха (повреждение не затирает загруженное) | TestR7: 5 тестов (структурные повреждения, а не только JSON) | PASS |
| R8 | На non-Windows plaintext включался автоматически | default_secret_store() при недоступном DPAPI возвращал FileSecretStore; ConnectionStore вызывал его сам | Автоматический fallback на plaintext | На non-Windows без явно выбранного backend — понятная ошибка (SecretStoreError); plaintext только явным решением вызывающего кода (dev/test); ветка проверена подменой _dpapi_available; на Windows DPAPI сохранён без fallback | TestR8: 3 теста (non-Windows ×2 через monkeypatch, Windows default DPAPI) | PASS |

## Тестовая инфраструктура

`tests/conftest.py`: tmp_path создаётся НЕПОСРЕДСТВЕННО в разрешённом месте `D:\GEPA-Prompt-Studio-RU\.test_tmp` — системный temp больше не затрагивается вовсе (rev. 3 всё ещё звала `tmp_path_factory.mktemp()` и переносила каталог). Уникальность: имя теста + счётчик сессии + случайный суффикс; каталоги других запусков не удаляются. Логика приложения не менялась.

## Изменение семантики прежних тестов (раскрыто)

1. `test_preflight_reserves_and_record_releases` — preflight возвращает объект `Reservation` (идентичность, exactly-once), а не float-сумму (float-резервы — первопричина R5).
2. `test_unknown_cost_allow_policy` — разрешённый вызов без цены теперь резервирует слот с cost_usd=None (не «None = нет резерва»).
3. `test_no_double_release` — освобождение по сумме удалено; проверяется no-op освобождение по id (смысл «повторное освобождение безвредно» сохранён).
4. Без правок, но с изменившейся семантикой: `test_max_attempts...` (flaky 500) — при default-политике повтор после sent-провала отклоняется политикой UNKNOWN (UnknownCostError — подкласс BudgetExceededError, проверка остаётся валидной); `test_preflight_estimates_before_send` и др. — без изменений ожиданий.

Попутное исправление (обнаружено при R6, в объёме замечания): 4xx-ответы (кроме 401/403/429) больше не маппятся в retryable ServerError — это детерминированный отказ, повторять его бессмысленно и затратно.

## Итог прогона

**242 passed** (12.8 s): 43 (ЭТАП 1) + 165 (ЭТАП 2 rev.1–3) + **34 новых проверки rev. 4** (tests/test_revision4.py, вкл. тесты-хранители).

## Области действия бюджетов и жизненный цикл резервов (явно)

**Скоупы (применяются одновременно, внешний tracker ничего не отменяет):**

- **Run** (tracker.budget без скоупа) — все записи и резервы tracker'а: весь запуск.
- **Connection** (scope_connection_id) — только записи/резервы данного подключения; лимит A не расходуется вызовами B.
- **Model** (scope_connection_id + scope_model_id) — только данная пара; расходы одной модели не расходуют лимит другой.
- Повторное подключение бюджета того же скоупа заменяет прежний (пересборка провайдера не дублирует ограничения).

**Жизненный цикл резерва (один резерв = один логический вызов):**

1. `preflight(...)` — атомарно (под RLock) проверяет все применимые бюджеты (вызовы, попытки, токены — по завершённым И находящимся в работе) и создаёт `Reservation` (слот + токены + оценка стоимости, либо cost=None при неизвестной цене).
2. Каждая HTTP-попытка: `check_attempt()` — max_attempts и политика UNKNOWN, затем отправка; отправленная попытка записывается отдельной записью (успех/провал; провал → UNKNOWN, не бесплатно).
3. Завершение: первая запись логического вызова финализирует резерв (exactly once); отмена async — sent-UNKNOWN (запрос в полёте — результат неизвестен), не-sent — audit-запись без биллинга.
4. `release_reservation(Reservation|id)` — идемпотентно по уникальному id; освобождение по сумме удалено (TypeError).

**Честные следствия (не баги, а консервативная политика):** при default `unknown_cost_policy="block"` — (а) отправленный провальный запрос (500/таймаут/отмена) делает биллинг неопределённым и БЛОКИРУЕТ повторные попытки и следующие вызовы до явного `allow`; (б) гарантированный жёсткий денежный лимит по-прежнему невозможен (in-flight + биллинг провайдера) — резервирование только сужает окно.

## Оставшиеся ограничения rev. 4 (честно)

1. Declared-цены (MODEL_PRICES и подключения) не являются verified-billing: usage подтверждает токены, не тариф; инвойс провайдера — конечная инстанция. CONFIRMED в CostState означает «usage + известный тариф», а не подтверждение биллинга провайдером.
2. Вспомогательные вызовы (GET /models) объявлены non-billable — declaration; если провайдер их биллит, инвойс превалирует.
3. Context-window проверка приблизительная (~4 chars/token), помечена как estimate.
4. Секреты: DPAPI — per-Windows-user; серверные/multi-user развёртывания — явный backend через протокол SecretStore (keyring/secrets manager); миграция реальных ключей не выполнялась (только фиктивные данные).
5. max_calls учитывает логические вызовы данного tracker'а; учёт нескольких процессов не объединяется (единый tracker — в рамках одного процесса).

## Подтверждения rev. 4

- **Живых API-вызовов не было** — все проверки на фиктивных ключах и подменённых транспортах; async-пути тоже используют MockTransport (случайная попытка сети в двух тестах, найденная при ревизии, устранена).
- **Реальные секреты не читались и не мигрировались.**
- **UI, REST API и следующий этап не начинались**; Docker не запускался; тяжёлые зависимости не устанавливались; новые файлы — только в D:\GEPA-Prompt-Studio-RU.

---

# REVISION 4.1 (2026-12-24) — два остаточных дефекта адаптера + блокировка сети в тестах

**Контекст:** архитектор подтвердил 242 теста rev. 4 с нулём попыток внешних соединений; приняты основные исправления rev. 4. Два остаточных дефекта исправлены точечно. Все проверки автономны. Живых API-вызовов не было; реальные секреты не читались; UI, REST API и следующий этап не начинались.

## Порядок работ (выполнен)

1. `tests/test_revision41.py` — 25 проверок; на HEAD падали **15** (оба дефекта воспроизведены; остальные — тесты-хранители). Блокировка сети введена ДО исправлений — все прогоны rev. 4.1 шли под ней.
2. Точечные исправления.
3. Полный прогон: **267 passed**.

## Дефект 1 — extra_body обходит привязку модели и оценку бюджета

| | |
|---|---|
| **Воспроизведение** | `chat(..., max_tokens=1, extra_body={"model": "unknown-price-expensive", "max_tokens": 99999})`: проверки прошли по cheap/max_tokens=1, в HTTP ушло `model: unknown-price-expensive, max_tokens: 99999`, учёт — по тарифу cheap (CONFIRMED) |
| **Причина** | `_resolve_model` проверял только именованный аргумент; SDK объединяет `extra_body` ПОВЕРХ типизированных параметров |
| **Исправление** | `_resolve_request_extras()` в chat/achat ДО require_configured/preflight: foreign Model ID в extra_body → отказ до отправки; эффективный лимит выхода берётся тот, что уйдёт в провод (extra_body['max_tokens'] > именованного; max_completion_tokens — второе написание того же лимита — тоже учитывается, берётся НАИБОЛЬШИЙ из присутствующих, консервативно); не-dict extra_body → отказ; безвредные ключи (seed, top_k, ...) проходят без изменений |
| **Тесты** | 8: отказ foreign model sync+async (MockTransport 0 вызовов, 0 записей, 0 резерва), бюджет по проводному лимиту, проводное тело (model/max_tokens), равная модель разрешена, passthrough безвредных ключей, не-dict отказ, max_completion_tokens в бюджете |

## Дефект 2 — неполный usage теряет выполненный запрос

| | |
|---|---|
| **Воспроизведение** | usage `{"prompt_tokens": 1, "completion_tokens": null}` → TypeError, записей 0, in_flight_calls=1 (утечка резерва), has_unknown_cost=False. Также: no-choices/empty-choices → сырые TypeError/IndexError, запись success=True при невозможности извлечь ответ |
| **Причина** | `_record_success` считал usage подтверждённым при ЛЮБОМ присутствующем поле; None попадал в расчёт стоимости; извлечение контента шло ПОСЛЕ записи и вне обработки ошибок |
| **Исправление** | `normalize_usage()` (base.py): подтверждение только при ОБОИХ корректных неотрицательных целых счётчиках — явный 0/0 остаётся CONFIRMED-нулём; отсутствующий/None/отрицательный/не-целочисленный счётчик → usage НЕ подтверждён → запись 0/0 с cost UNKNOWN (None в агрегаты не попадает); извлечение контента ПЕРЕНЕСО ДО записи и обёрнуто: любая ошибка обработки ответа после отправки → аудиторская запись (sent, success=False, UNKNOWN), резерв финализируется ровно один раз, sanitized ProviderError (raise from None); дублей записей нет |
| **Тесты** | 11: null-счётчик (главный кейс: запись сохранена, UNKNOWN, резерв закрыт, текст возвращён), usage отсутствует / null, один счётчик отсутствует, 0/0 = подтверждённый ноль, отрицательный/нечисловой счётчик, no-choices / empty-choices (аудит + sanitized, ровно 1 запись) — всё в sync и async; после partial-usage следующая покупка блокируется default-политикой |

## Тестовая страховка — блокировка внешней сети (conftest)

`_no_external_network` (autouse, на каждый тест): записывает и ОТМЕНЯЕТ попытки —
- `socket.connect` / `connect_ex` на не-loopback (sync HTTP, selector-loop async);
- `socket.getaddrinfo` не-локальных имён (DNS — тоже сетевая попытка);
- `httpx.HTTPTransport.handle_request` / `httpx.AsyncHTTPTransport.handle_async_request` — движки реальных httpx-клиентов; на Windows proactor соединение идёт через C-уровневый ConnectEx в обход socket.connect, поэтому транспортный уровень обязателен для видимости async-попыток.

Loopback (127.*, ::1, localhost, имя хоста) разрешён — внутренний socketpair Windows asyncio работает. `httpx.MockTransport` (sync и async) — отдельный класс, не затронут. Попытка видна проверке ДАЖЕ если код перехватил исключение: autouse-fixture проверяет журнал после теста и валит тест при непустом журнале (`network_attempts`-фикстура даёт тестам, проверяющим сам блок, доступ к журналу с обязательной очисткой). Живые проверки — отдельный явно запускаемый сценарий `scripts/live_test_gepa.py` (не pytest, блок не применяется).

Факт работы блока в наборе: TestR11 — прямой socket.connect, DNS, httpx sync/async отклонены и зафиксированы; socketpair и MockTransport работают. Попутно блок немедленно поймал забытый async-mock в двух тестах этой же ревизии (исправлены) — доказательство полезности.

## Итог прогона

**267 passed** (15.0 s): 242 (rev. 1–4) + **25 новых** (tests/test_revision41.py). Прежние тесты не ослаблялись, семантика не менялась.

## Подтверждения

- Попыток внешних соединений при полном прогоне: **0** (любая попытка валит свой тест — блок активен на каждом тесте набора).
- Выполненный запрос больше не теряется при ошибке разбора ответа: частичный/битый usage и malformed-ответ дают аудиторскую запись с UNKNOWN и корректно закрытым резервом (тесты R10).
- Реальные секреты не читались; ключи не запрашивались; UI, REST API и следующий этап не начинались; Docker не запускался; тяжёлые зависимости не устанавливались.

## Оставшиеся ограничения

- Политики UNKNOWN консервативны (как в rev. 4): sent-провал/частичный usage блокируют следующие вызовы при default "block" — это осознанный выбор, не дефект.
- multi-choice (n>1) и прочие параметры, множащие вывод, учитываются post-hoc по фактическому usage; pre-flight-оценка считается на одно завершение (оценка приблизительна по построению).
- Блок сети — страховой пояс уровня pytest-сессии одного процесса; живой сценарий обязан обеспечивать собственные лимиты бюджета.

---

# REVISION 4.2 (2026-12-24) — конфликт лимита выхода: проверка = провод

**Контекст:** архитектор подтвердил 267 тестов rev. 4.1 и исправление обработки неполного usage. Один остаточный дефект закрыт точечно; переработки архитектуры нет. Живых API-вызовов не было; реальные секреты не читались; UI, REST API и следующий этап не начинались.

## Воспроизведение (падало на HEAD — подтверждено)

При `BudgetConfig(max_completion_tokens=10)`: `chat(..., max_tokens=1, max_completion_tokens=1, extra_body={"max_completion_tokens": 99999})` — preflight пропускал (проверял 1), MockTransport получал тело с `max_completion_tokens: 99999`. Проверка и провод расходились.

**Причина:** `value = kwargs.get(key) or extra_body.get(key)` — при наличии обоих значений для проверки брался typed-параметр, хотя SDK затем перекрывает его extra_body; плюс truthiness (0/None маскировались под отсутствие).

## Эмпирическая семантика объединения тела SDK (зафиксирована перехватывающим транспортом)

- `extra_body[key]` при наличии ключа перекрывает typed-параметр того же имени (per key);
- typed-параметр, явно равный None, попадает в тело как **null** (None ≠ отсутствие);
- `max_tokens` и `max_completion_tokens` — два написания одного лимита; при разных значениях обоих в теле неизвестно, какое применит провайдер.

## Выбранное правило разрешения (итог)

1. **Проводное значение каждого ключа** = значение из extra_body, если ключ там присутствует, иначе typed-значение. Присутствие — по `in`, не по truthiness.
2. **Явный null** (null в extra_body или typed `max_completion_tokens=None`) → отказ до отправки: null не является отсутствием и не может быть проверен бюджетом.
3. **Некорректные значения** (bool / не-целые / < 1) — отказ для всех написаний (именованный, kwargs, extra_body).
4. **Оба написания в теле с разными значениями — отказ ДО отправки** (неоднозначное разрешение запрещено; требование 2 выполнено). Одинаковые значения — разрешены.
5. **Бюджет и контекст проверяются по лимиту, реально остающемуся в теле** (максимум из оставшихся; после п.4 значения равны). Connection-default (`max_tokens` подключения) попадает в тело только при отсутствии `max_completion_tokens` (современное написание замещает устаревшее) — искусственный конфликт с дефолтом не создаётся.
6. Привязка Model ID, безопасные extra_body, обработка usage — без изменений (rev. 4 / 4.1). sync и async исправлены одинаково (один и тот же резолвер).

## Регрессионные тесты (29, tests/test_revision42.py; на HEAD падали 14)

Проверяют число вызовов MockTransport и фактическое тело запроса:

- главный repro (typed=1, kwargs mct=1, eb=99999) — отказ до отправки, 0 вызовов, 0 записей, 0 резерва — sync и async;
- typed=99999 / extra_body=1 — провод несёт 1, проверка по 1, запрос уходит;
- named=1 / eb=99999 (написание max_tokens) — бюджет видит проводные 99999 → BudgetExceededError, 0 вызовов; и положительный вариант (eb=3 → тело 3);
- одинаковые значения обоих написаний — разрешены, оба в теле;
- оба написания с разными значениями (typed/typed, eb/eb, named/eb) — отказ, 0 вызовов;
- конфликт с default: подключение с max_tokens=5 + явный mct=50 → в теле только mct (дефолт не создаёт конфликта), бюджет видит 50; дефолт сам по себе работает и проверяется бюджетом;
- null/некорректные: eb mct 0 / −5 / True / "99999" / null; kwargs mct 0 / null; named mt 0 / −1 / True; eb mt null / 2.5 — все отказаны до отправки (0 вызовов);
- отсутствие ≠ null: без параметров — запрос уходит без лимитов в теле; явный null — отказ;
- async: null отказан; положительный путь несёт mct в тело.

## Изменение семантики одного теста rev. 4.1 (раскрыто)

`test_max_completion_tokens_kwarg_counts_in_budget` (max_tokens=1 + max_completion_tokens=99999): раньше разрешалось по максимуму и блокировалось бюджетом (BudgetExceededError); теперь эти два написания с разными значениями отклоняются КОНФЛИКТОМ до отправки (ProviderError). Цель защиты (нет обхода) не изменилась — отказ происходит раньше и явно. Остальные 266 тестов без правок.

## Итог прогона

**296 passed** (24.0 s): 267 (rev. 1–4.1) + **29 новых** (tests/test_revision42.py, вкл. параметризованные).

## Подтверждения

- Попыток внешних соединений при полном прогоне: **0** (блок сети rev. 4.1 активен на каждом тесте).
- Проверка бюджета/контекста теперь всегда согласована с фактическим телом запроса; неоднозначные лимиты не отправляются.
- Ключи не запрашивались; реальные секреты не читались; UI, REST API, серверный деплой и боты не начинались; Docker не запускался; тяжёлые зависимости не устанавливались.

## Оставшиеся ограничения

- Отказ конфликта написаний — консервативный выбор (провайдер мог бы применить один из них); пользователь может послать одно написание или одинаковые значения.
- Прочие ограничения rev. 4/4.1 действуют (approximate-оценки, multi-choice post-hoc, пер-процессный учёт, DPAPI per-user).
