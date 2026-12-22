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

## Матрица провайдеров (состояние на конец ЭТАПА 2)

| Провайдер | Протокол | Адаптер | Base URL | Статус | Модальности (declared) | Цена (declared) |
|-----------|----------|---------|----------|--------|------------------------|-----------------|
| OpenAI | OpenAI-compatible | ✅ реализован | api.openai.com/v1 | NOT CONFIGURED | text, image_input, structured_output, streaming, tool_calling | 0.15/0.60 $ per 1M (gpt-4o-mini) |
| DeepSeek | OpenAI-compatible | ✅ реализован | api.deepseek.com/v1 | NOT CONFIGURED | text, streaming, structured_output, tool_calling | 0.27/1.10 $ per 1M |
| Mistral | OpenAI-compatible | ✅ реализован | api.mistral.ai/v1 | NOT CONFIGURED | text, streaming, tool_calling, structured_output | неизвестна |
| Qwen (DashScope) | OpenAI-compatible (compatible-mode) | ✅ реализован | dashscope-intl.aliyuncs.com/compatible-mode/v1 | NOT CONFIGURED | text, streaming, structured_output, tool_calling | неизвестна |
| GLM (Zhipu) | OpenAI-compatible | ✅ реализован | open.bigmodel.cn/api/paas/v4 | NOT CONFIGURED | text, streaming | неизвестна |
| Kimi (Moonshot) | OpenAI-compatible | ✅ реализован | api.moonshot.cn/v1 | NOT CONFIGURED | text, streaming | неизвестна |
| MiniMax | OpenAI-compatible | ✅ реализован | api.minimax.chat/v1 | NOT CONFIGURED | text, streaming | неизвестна |
| OpenRouter | OpenAI-compatible | ✅ реализован | openrouter.ai/api/v1 | NOT CONFIGURED | text, streaming, structured_output, tool_calling | varies per model |
| **GigaChat** | проприетарный | ❌ требуется свой адаптер | — | **NOT CONFIGURED** (всегда, пока нет адаптера) | — | — |
| **YandexGPT** | проприетарный (Yandex Cloud + folder_id) | ❌ требуется свой адаптер | — | **NOT CONFIGURED** (всегда, пока нет адаптера) | — | — |

**Важно:**
- Все цены и модальности выше — **declared**, взяты из документации провайдеров и не проверены живыми вызовами. При неизвестной цене стоимость вызова записывается как `None` (мы не выдумываем цены).
- GigaChat и YandexGPT технически не могут получить статус выше NOT CONFIGURED, пока не реализованы их собственные адаптеры — это закреплено в коде (`protocol="custom_required"`).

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
