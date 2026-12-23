# UI_PROVIDERS_SECTION.md — Архитектура раздела «ИИ-провайдеры и модели»

**Проект:** GEPA-Prompt-Studio-RU
**ЭТАП:** 2 (архитектура интерфейса; сам UI — будущий этап, код не создаётся)
**Дата:** 2026-12-23
**Статус:** СПРОЕКТИРОВАНО (документ), реализация — после согласования отдельного этапа

---

## 1. Назначение

Отдельный русскоязычный раздел приложения, через который владелец **самостоятельно** подключает провайдеров и модели — без редактирования `.env` и без терминала. `.env` остаётся дополнительным способом конфигурации для разработчиков и серверного развёртывания.

Макет карточек (сcreenshot владельца, 2026-12-23): Mistral AI, OpenAI, OpenRouter, DeepSeek, Claude, Gemini, Qwen, MiniMax, Kimi, GLM, Groq, GigaChat, YandexGPT + плитка «Custom API».

## 2. Экран и элементы

| Элемент | Поведение | Backend-API (будущий) |
|---------|-----------|----------------------|
| Карточки провайдеров с логотипами | 13 готовых + Custom API; статус на карточке | `GET /api/connections` + каталог `ProviderRegistry.all_specs()` |
| Кнопка «Подключить» | Открывает форму ввода ключа | — |
| Поле ввода API-ключа | Ввод с маскированием; ключ уходит на backend по локальному API, **никогда не сохраняется в localStorage** | `POST /api/connections` (ключ → SecretStore) |
| «Проверить подключение» | Живой вызов (например, GET /models); результат — статус | `POST /api/connections/{id}/check` |
| «Получить модели» | Список моделей ключа | `provider.list_models()` → `ModelRegistry.add_models_from_api` |
| Выбор моделей из списка | Чекбоксы; доступность UNKNOWN до реальной проверки | `ModelRegistry` |
| Ручное добавление Model ID | Произвольный id | `ModelRegistry.add_model(added_manually=True)` |
| Настройки параметров модели | temperature, max_tokens, context_window, timeout, retry | `ConnectionConfig` |
| Назначение моделей на роли | 6 ролей агентов | `ModelRegistry.assign_role` |
| Добавление Custom API Provider | Полная форма (см. §4) | `ConnectionStore.create` |
| Расходы и токены | По каждому провайдеру отдельно | `CostTracker.summary()` per connection |
| Настройка лимитов | max_cost_usd, max_calls, per-model лимиты | `BudgetConfig` / `ModelEntry.max_cost_usd` |
| Статусы подключения | NOT CONFIGURED / CONFIGURED / TESTED + доступность моделей | честные статусы, без «зелёных» непроверенных |
| Сообщения об ошибках | На русском языке, без утечки ключей | маппинг `ProviderError` → русские тексты |

## 3. Безопасность ключей (обязательные правила)

1. **Никакого localStorage** для ключей. Браузер/UI передаёт ключ один раз по локальному HTTPS/API на backend; backend кладёт его в `SecretStore` (сейчас — `FileSecretStore` в `.gepa_studio/secrets.json`, gitignored; далее — DPAPI/keyring backend через тот же протокол).
2. Ключи никогда не попадают в логи, отчёты, Git, аналитику и тексты ошибок. `ConnectionInfo` и все list-view гарантированно не содержат секретов (покрыто тестом `test_list_view_has_no_secrets`).
3. Отображение ключа в UI — только маска вида `sk-…abcd` (последние 4 символа), и только по явному действию пользователя.
4. **Rev. 3:** на Windows по умолчанию используется **DpapiSecretStore** (шифрование ОС через CryptProtectData, scope CurrentUser; без молчаливого fallback на открытый JSON; смешение backend'ов запрещено). `FileSecretStore` (plaintext) — только явный opt-in для локальной dev/test. Для серверного/multi-user режима — явный выбор backend через протокол `SecretStore` (OS keyring / secrets manager); DPAPI привязан к пользователю Windows и не подходит для multi-user сервера. Секретные HTTP-заголовки хранятся через тот же SecretStore; в конфигурации только ссылки.

## 4. Форма Custom API Provider (полный набор полей)

Название · API Key · Base URL · Model ID · Тип авторизации (Bearer / x-api-key / custom header / none) · Дополнительные HTTP-заголовки · Temperature · Max Tokens · Context Window · Timeout · Retry Policy (число повторов) · Поддерживаемые возможности модели (чекбоксы модальностей) · Лимиты расходов (max_cost_usd, max_calls) · Declared-цены за 1M токенов (опционально; без них вызовы блокируются политикой unknown-cost).

Неограниченное количество независимых подключений; создание/редактирование/удаление/сохранение — `ConnectionStore` (CRUD покрыт тестами).

## 5. Состояния и честность статусов в UI

- Провайдер в каталоге ≠ рабочая интеграция. Карточка показывает: «В каталоге», «Ключ задан (не проверен)», «Проверен живым вызовом (дата)».
- Модель: «Не проверена» (UNKNOWN) до реального вызова; «Доступна»/«Недоступна» — только по факту проверки.
- Бюджет: UI показывает spent + reserved + projected; предупреждение «гарантированный жёсткий лимит невозможен при параллельных запросах» — явным текстом.
- Резервные модели: переключение на платный fallback требует явного подтверждения пользователя в UI ( FailoverPolicy, по умолчанию запрещено).

## 6. Связь с существующим кодом (уже реализовано на ЭТАПЕ 2)

```
UI (будущее)  →  REST API (ЭТАП 4)  →  ConnectionStore / ModelRegistry /
                                         ProviderRegistry / CostTracker
              →  factory.build_provider() → OpenAICompatibleProvider
              →  gepa_bridge → GEPA optimize / optimize_anything
```

Скрипт `scripts/live_test_gepa.py` сохранён: в дальнейшем его сценарий запускается кнопкой «Тест GEPA» из этого раздела (с теми же ограничениями бюджета, заданными владельцем).
