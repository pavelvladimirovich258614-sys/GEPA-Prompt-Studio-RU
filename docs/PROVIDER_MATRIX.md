# PROVIDER_MATRIX.md — Матрица провайдеров

**Проект:** GEPA-Prompt-Studio-RU
**ЭТАП:** 2
**Дата:** 2026-12-23

---

## Принципы честности статусов

| Статус | Значение |
|--------|----------|
| **NOT CONFIGURED** | API-ключ не задан (или протокол требует нестандартного адаптера). Провайдер недоступен. |
| **CONFIGURED** | Ключ задан, адаптер существует, но **ни один живой вызов не выполнен**. Работоспособность не подтверждена. |
| **TESTED** | Реальный живой вызов успешен. Устанавливается только фактом живой проверки. |

Capabilities (модальности) делятся на **declared** (задекларированы в коде/документации провайдера) и **verified** (подтверждены живым вызовом). На этом этапе verified-подмножество пусто для всех провайдеров.

---

## Матрица провайдеров (состояние на конец ЭТАПА 2, rev. 2026-12-23)

**В каталоге — 13 провайдеров. Наличие в каталоге НЕ означает рабочую интеграцию:** все они NOT CONFIGURED (ключи не заданы),Capabilities — declared, не verified. GigaChat/YandexGPT дополнительно требуют собственных адаптеров.

| # | Провайдер | Протокол | Base URL (предустановлен) | Auth | Адаптер | Статус |
|---|-----------|----------|---------------------------|------|---------|--------|
| 1 | Mistral AI | OpenAI-compatible | api.mistral.ai/v1 | Bearer | ✅ | NOT CONFIGURED |
| 2 | OpenAI | OpenAI-compatible | api.openai.com/v1 | Bearer | ✅ | NOT CONFIGURED |
| 3 | OpenRouter | OpenAI-compatible | openrouter.ai/api/v1 | Bearer | ✅ | NOT CONFIGURED |
| 4 | Anthropic Claude | OpenAI-compat layer | api.anthropic.com/v1/ | x-api-key + anthropic-version | ✅ (с оговорками compat-режима) | NOT CONFIGURED |
| 5 | Google Gemini | OpenAI-compat endpoint | generativelanguage.googleapis.com/v1beta/openai/ | Bearer (Google key) | ✅ | NOT CONFIGURED |
| 6 | DeepSeek | OpenAI-compatible | api.deepseek.com/v1 | Bearer | ✅ | NOT CONFIGURED |
| 7 | Qwen / Alibaba | OpenAI-compatible (compatible-mode) | dashscope-intl.aliyuncs.com/compatible-mode/v1 | Bearer | ✅ | NOT CONFIGURED |
| 8 | MiniMax | OpenAI-compatible | api.minimax.chat/v1 | Bearer | ✅ | NOT CONFIGURED |
| 9 | Kimi / Moonshot | OpenAI-compatible | api.moonshot.cn/v1 | Bearer | ✅ | NOT CONFIGURED |
| 10 | GLM / Zhipu | OpenAI-compatible | open.bigmodel.cn/api/paas/v4 | Bearer | ✅ | NOT CONFIGURED |
| 11 | Groq | OpenAI-compatible | api.groq.com/openai/v1 | Bearer | ✅ | NOT CONFIGURED |
| 12 | GigaChat | проприетарный | — | — | ❌ нужен свой адаптер | NOT CONFIGURED (всегда, пока нет адаптера) |
| 13 | YandexGPT | проприетарный (Cloud + folder_id) | — | — | ❌ нужен свой адаптер | NOT CONFIGURED (всегда, пока нет адаптера) |
| + | **Custom API** | OpenAI-compatible (любой) | задаёт пользователь | Bearer / x-api-key / custom / none | ✅ через ConnectionStore | независимые подключения, unlimited |

Пользователь **не ищет Base URL** для стандартных провайдеров — адреса предустановлены в каталоге (`KNOWN_PROVIDERS`). Runtime-регистрация новых провайдеров: `ProviderRegistry.register_provider(spec)` (покрыто тестами).

**Важно:**
- Все цены и модальности выше — **declared**, взяты из документации провайдеров и не проверены живыми вызовами. При неизвестной цене стоимость вызова записывается как `None` (мы не выдумываем цены).
- GigaChat и YandexGPT технически не могут получить статус выше NOT CONFIGURED, пока не реализованы их собственные адаптеры — это закреплено в коде (`protocol="custom_required"`).

## Mistral AI — детали (выбор владельца для первого живого теста, 2026-12-23)

- **Цены (declared, docs.mistral.ai/inference/pricing, проверено 2026-12):** mistral-small-latest — $0.15 / 1M input токенов, $0.60 / 1M output токенов. Занесены в каталог `registry.py`, поэтому бюджет `max_cost_usd` вычислим и принудителен. После первого живого вызова цены будут сверены с фактическим usage.
- **Rate limits:** зависят от организации и tier'а (Free/Pro/Max/Team/Enterprise) и модели; точные публичные цифры не публикуются. Просмотр: Mistral Admin Panel › API › Rate limits; при превышении API возвращает 429 (наш адаптер повторяет такие ошибки с backoff, число повторов задаётся `max_retries`). Priority Tier — по отдельному соглашению, наценка 1.75x.
- **Список моделей ключа:** `provider.list_models()` (GET /models) — реализовано; живой тест сверяет доступность `mistral-small-latest` перед запуском и останавливается с отчётом, если модель недоступна (без переключения на другие модели).
- **Один ключ — разные модели на роли:** поддерживается (`GEPA_STUDIO_ROLE_<ROLE>=mistral:<model>`), покрыто тестом `test_same_provider_different_models_per_role_one_key`.
- **Подписка Le Chat и API (La Plateforme) — разные продукты с разной биллинг-системой;** использование «квоты подписки» через API-ключ зависит от типа ключа и плана владельца — проверяется в консоли Mistral владельцем. Подписка НЕ означает неограниченный доступ к API.

---

## Revision 2026-12-23 (требования владельца): подключения, Custom API, модели, бюджет

### ConnectionStore — независимые подключения (CRUD)
`src/gepa_studio/connections.py`. Подключение — самостоятельный объект (не env-переопределение): название, base_url, model_id, тип авторизации, доп. заголовки, temperature, max_tokens, context_window, timeout, retry policy, capabilities, лимиты расходов, declared-цены. Неограниченное число подключений, в т.ч. несколько соединений одного провайдера с разными ключами. Хранение: `.gepa_studio/connections.json` (БЕЗ секретов) + `.gepa_studio/secrets.json` (ключи, gitignored). CRUD покрыт тестами.

### Custom API Provider
`factory.build_provider(connection, store)` — создание рантайм-провайдера из сохранённого подключения с его ключом, заголовками, лимитами и учётом расходов. Custom API — дополнительный механизм рядом с готовыми интеграциями, не их замена.

### ModelRegistry
`src/gepa_studio/models.py`. Модели привязаны к подключениям: ручное добавление Model ID, импорт списка через GET /models, enable/disable, primary, назначение на 6 ролей, per-model лимиты. Доступность — UNKNOWN до реальной проверки. **FailoverPolicy: автоматическое переключение на платный резерв запрещено без явного одобрения пользователя** (по умолчанию deny, покрыто тестами).

### Бюджет (усиленный)
`pricing.py`: предоплатная оценка стоимости (`preflight`) с резервированием до отправки запроса; политика unknown-cost по умолчанию **block** (неизвестная цена ≠ бесплатный вызов); учёт ВСЕХ вызовов включая retries (`attempts`) и auxiliary (list_models); per-call cap. **Честное ограничение:** при параллельных/уже отправленных запросах гарантированный жёсткий лимит невозможен — резервирования сужают окно превышения, но не устраняют его. Это явно задокументировано в коде и не заявляется как гарантия.

---

## Роли моделей

Шесть независимых ролей; каждая назначается отдельно через переменную окружения:

| Роль | Env-переменная | Назначение |
|------|----------------|------------|
| task_model | `GEPA_STUDIO_ROLE_TASK_MODEL` | Выполнение тестового задания с кандидатом |
| reflection_model | `GEPA_STUDIO_ROLE_REFLECTION_MODEL` | Анализ ошибок и предложение улучшений (GEPA reflection) |
| evaluator_model | `GEPA_STUDIO_ROLE_EVALUATOR_MODEL` | Оценка результата |
| vision_model | `GEPA_STUDIO_ROLE_VISION_MODEL` | Анализ изображений/видео (VLM) |
| audio_model | `GEPA_STUDIO_ROLE_AUDIO_MODEL` | Анализ/генерация аудио |
| prompt_generator_model | `GEPA_STUDIO_ROLE_PROMPT_GENERATOR_MODEL` | Генерация исходных (seed) промптов |

Формат значения: `<provider>:<model>`, например:
```
GEPA_STUDIO_ROLE_TASK_MODEL=deepseek:deepseek-chat
GEPA_STUDIO_ROLE_REFLECTION_MODEL=openai:gpt-4o-mini
```

Роли **не привязаны** к одному провайдеру: task и reflection могут быть у разных провайдеров (проверено автотестом `test_roles_are_independent`).

---

## Переменные окружения провайдера

```
GEPA_STUDIO_PROVIDER_<NAME>_API_KEY    — ключ (секрет; в .env, не в Git)
GEPA_STUDIO_PROVIDER_<NAME>_BASE_URL   — переопределение base URL
GEPA_STUDIO_PROVIDER_<NAME>_MODEL      — модель по умолчанию
```

`<NAME>` — uppercase-имя провайдера: `OPENAI`, `DEEPSEEK`, `MISTRAL`, `QWEN`, `GLM`, `KIMI`, `MINIMAX`, `OPENROUTER`, `GIGACHAT`, `YANDEXGPT`.

---

## Ограничения расходов

Реализованы в `CostTracker` + `BudgetConfig`:
- `max_cost_usd` — жесткий лимит стоимости (проверяется перед каждым вызовом);
- `max_calls` — лимит числа вызовов;
- `max_prompt_tokens` / `max_completion_tokens` — лимиты токенов;
- `timeout_seconds` — таймаут запроса;
- `max_retries` — число повторов (tenacity, exponential backoff; повторяются только retryable-ошибки: 429, 5xx, timeout; 401/403 не повторяются).

**Verified-поведение (автотест):** при исчерпании бюджета провайдера во время GEPA-прогона траты останавливаются (число metreified-вызовов не превышает лимит). GEPA 0.1.4 при этом перехватывает ошибку reflection LM и продолжает цикл без новых кандидатов — исключение наружу не пробрасывается. Это задокументированное поведение, покрытое тестом `test_gepa_run_respects_provider_budget`.
