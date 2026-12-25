# AGENTS.md — Инструкции для AI-агентов

## Проект

**GEPA-Prompt-Studio-RU** — русскоязычный ИИ-промпт-инженер на основе фреймворка GEPA.

**Владелец:** Павел Новопольцев
**Рабочая директория:** `D:\GEPA-Prompt-Studio-RU`
**Текущий этап:** модельная генерация промпта из сырья без анкеты (model-first), видимая активная модель, двухколоночный рабочий экран, подсказки «?» и инструкции во всех разделах; контрольная точка и следующий шаг — `docs/PROJECT_STATE.md`

---

## Критические правила

### 0. GitHub и сохранение работы (поручение владельца)
- Основной репозиторий: `https://github.com/pavelvladimirovich258614-sys/GEPA-Prompt-Studio-RU`.
- Сохранять завершённые проверенные части работы коммитами и отправлять их на GitHub по мере разработки. Обычный push разрешён владельцем; force-push и публикация секретов не разрешены.
- Перед работой проверить ветку и дерево, получить изменения из GitHub; при чистом дереве обновляться через `pull --ff-only`. Не перезаписывать изменения другого агента.
- Добавлять конкретные файлы задачи, просматривать staged diff. Исключить ключи, `.gepa_studio/`, окружения, кэши, тестовые данные и пользовательские результаты.
- Новые сообщения коммитов, README и пользовательские документы писать по-русски. Старую историю и программные идентификаторы ради перевода не менять.
- После push проверять результат и указывать опубликованный SHA. При ошибке не называть локальный коммит опубликованным.
- Порядок работы: `CONTRIBUTING.md`. Фонового автоматического коммита нет: правило выполняет работающий разработчик или агент.
- **Автономный цикл GEPA (поручение владельца):** завершённые проверенные изменения GEPA агент самостоятельно коммитит, отправляет на GitHub, разворачивает штатным способом (`scripts/server/deploy.sh`) и проверяет по внешнему адресу `https://gepa-studio.cc.cd`. Отдельное подтверждение обычного деплоя не требуется. Исключения — секреты, необратимые действия и любые изменения чужих служб (Ермес: `psycholog-bot`, `hermes-proxy`, `support-bot` — не трогать).
- Приоритет текущего продукта: студия на компьютере с облачными моделями; закрытый серверный экземпляр для владельца разрешён отдельным поручением (см. `docs/PROJECT_STATE.md`, `docs/SERVER_DEPLOY.md`); подключение ботов Telegram/MAX и публичная регистрация по-прежнему не входят.

### 1. Рабочая директория
- **Единственный актуальный путь:** `D:\GEPA-Prompt-Studio-RU`
- Не использовать `D:\AI\GEPA-Prompt-Studio-RU` (этот путь отменён владельцем)
- Все новые файлы создавать только внутри `D:\GEPA-Prompt-Studio-RU`

### 2. Виртуальное окружение
- Использовать `.venv` внутри проекта: `D:\GEPA-Prompt-Studio-RU\.venv`
- Python: 3.12.12
- Активация: `.venv\Scripts\activate` (Windows) или прямой вызов `.venv/scripts/python.exe`

### 3. Установка пакетов
- Использовать `uv pip install --python .venv/scripts/python.exe <package>`
- Кэш uv направлять на диск D: `export UV_CACHE_DIR="/d/AI/_cache/uv"`
- Не устанавливать глобально новые программы без согласования
- Не изменять системные переменные без согласования

### 4. GEPA — официальный фреймворк
- **Версия:** 0.1.4 (PyPI stable)
- **Не подменять** GEPA обычным LLM-вызовом с просьбой переписать промпт
- Использовать реальный API: `gepa.optimize()` или `gepa.optimize_anything()`
- Сверять методы и параметры с установленной версией, не выдумывать

### 5. Секреты
- API-ключи хранить в `.env` (файл в `.gitignore`)
- Не выводить секреты в консоль, логи, отчёты
- Использовать `.env.example` как шаблон
- Ключи провайдеров: `GEPA_STUDIO_PROVIDER_<NAME>_API_KEY` (см. `.env.example`)

### 6. Честность статусов (критично)
- Провайдер без ключа — **NOT CONFIGURED**, с ключом но без живого вызова — **CONFIGURED**, и только реальный успешный вызов даёт **TESTED**. Никогда не выдавать CONFIGURED за работающий провайдер. Наличие провайдера в каталоге ≠ рабочая интеграция.
- Модальности провайдера: declared ≠ verified. Не утверждать поддержку image/video/audio, пока не подтверждено живым вызовом.
- Не утверждать, что промпт «улучшен экспериментально», если сравнивался только текст промпта (стратегия PRO). Утверждение об улучшении результата допустимо только для стратегии DEEP с реальной генерацией.
- Генерация видео/изображений — только после явного подтверждения бюджета владельцем.
- GigaChat/YandexGPT: проприетарные протоколы, своих адаптеров нет — статус всегда NOT CONFIGURED, не имитировать поддержку.

### 6б. Бюджет и секреты (требования владельца 2026-12-23)
- Проверять прогнозируемую стоимость ДО отправки запроса (`CostTracker.preflight`); неизвестная цена НЕ считается бесплатной (по умолчанию блокировка, `unknown_cost_policy="block"`).
- Учёт ВСЕХ вызовов: генерация, рефлексия, оценка, retry-попытки (`attempts`), auxiliary (list_models).
- Не заявлять «гарантированный жёсткий лимит»: при параллельных/уже отправленных запросах он невозможен; резервирования только сужают окно превышения.
- Автоматическое переключение на платные резервные модели ЗАПРЕЩЕНО без явного одобрения пользователя (`FailoverPolicy`, default deny).
- Ключи — только через `SecretStore` (`.gepa_studio/secrets.json`, gitignored). На Windows default — **DpapiSecretStore** (шифрование ОС, без silent fallback); на платформах без DPAPI `default_secret_store()` БРОСАЕТ ошибку — plaintext `FileSecretStore` только явным opt-in для dev/test (rev. 4), автоматического fallback нет. Никакого localStorage, никогда не логировать и не коммитить ключи. Секретные HTTP-заголовки — тоже через SecretStore (в конфиге только ссылки); неизвестные заголовки не считаются безопасными без явной отметки `safe_header_names`. Очищенные ошибки поднимаются `raise ... from None` — секрет не возвращается через __cause__/__context__ в traceback/logging (rev. 4). Хранилища: строгая структурная валидация записей и atomic-записи; повреждение → явная ошибка, не молча пустое хранилище (rev. 4).
- Цены привязаны к КОНКРЕТНОЙ модели (`MODEL_PRICES` + provenance source/date); смена Model ID не наследует цену; неизвестная цена блокирует платный вызов по умолчанию. Declared-цена ≠ verified billing.
- Бюджеты применяются одновременно и СКОУПИРОВАНО (rev. 4): run (весь tracker) + connection (scope_connection_id) + model (connection+model); лимит одного подключения/модели не расходуется другими; повторное подключение бюджета того же скоупа ЗАМЕНЯЕТ прежний (без дублей); внешний tracker не отменяет ни один. preflight резервирует слот логического вызова + токены АТОМАРНО — параллельные запросы не обходят max_calls (in-flight учитывается). Резерв — уникальный `Reservation` (exactly-once release по id; по сумме — удалено). Missing usage никогда не записывается как $0 (CostState.UNKNOWN); каждая отправленная HTTP-попытка — отдельная запись (sent-провал → UNKNOWN, не бесплатно); при default `unknown_cost_policy="block"` повтор после sent-провала отклоняется политикой UNKNOWN.
- Подключения пользователей — объекты `ConnectionStore` (CRUD), а НЕ env-переопределения. `.env` остаётся способом конфигурации для разработчиков/сервера.
- Живой тест GEPA отложен владельцем до реализации UI-раздела; скрипт `scripts/live_test_gepa.py` сохранён. Платных вызовов без явного разрешения не делать.

### 7. Код и документация
- Код, имена функций, внутренние модули — на английском
- Пользовательский интерфейс, документация — на русском
- Не создавать фиктивные реализации будущих компонентов

---

## Структура проекта

```
D:\GEPA-Prompt-Studio-RU\
├── .venv\                  # Виртуальное окружение (не коммитить)
├── docs\                   # Документация (вкл. research/ — сырые материалы)
├── src\gepa_studio\        # Код студии: Provider Manager, подготовка задачи,
│                           #   prompt_gen (seed-промпты), experiments (QUICK/PRO/DEEP),
│                           #   storage (SQLite-история), app (локальный FastAPI + RU-интерфейс)
├── scripts\                # start_studio.ps1 (запуск приложения), e2e_check.py, live_test_gepa.py
├── tests\                  # Тесты (pytest, 560 шт.; conftest блокирует внешнюю сеть)
├── gepa-official\          # Клон GEPA для изучения (не коммитить)
├── .env.example            # Шаблон переменных окружения
├── .gitignore
├── AGENTS.md               # Этот файл
├── pyproject.toml
└── README.md
```

---

## Provider Manager — шпаргалка (ЭТАП 2)

```python
from gepa_studio.registry import ProviderRegistry
from gepa_studio.types import ModelRole, BudgetConfig, Modality
from gepa_studio.gepa_bridge import as_reflection_lm, as_task_lm

reg = ProviderRegistry()  # читает os.environ

# Статусы всех провайдеров (честные):
reg.all_statuses()  # {'openai': NOT CONFIGURED, 'deepseek': NOT CONFIGURED, ...}

# Создание провайдера (OpenAI-compatible: openai, deepseek, mistral,
# qwen, glm, kimi, minimax, openrouter):
provider = reg.create("deepseek", model="deepseek-chat",
                      budget=BudgetConfig(max_cost_usd=1.0, max_calls=100))

# Назначение ролей через env: GEPA_STUDIO_ROLE_<ROLE>=<provider>:<model>
provider = reg.create_for_role(ModelRole.REFLECTION)

# Интеграция с GEPA 0.1.4 (без litellm):
from gepa.optimize_anything import optimize_anything, GEPAConfig, EngineConfig, ReflectionConfig
config = GEPAConfig(
    engine=EngineConfig(max_metric_calls=10),
    reflection=ReflectionConfig(reflection_lm=as_reflection_lm(provider)),
)

# Mock для автономных тестов (без сети):
from gepa_studio.providers.mock import MockProvider
mock = MockProvider(response_text="...", fail_with="rate_limit")  # инъекция ошибок
```

### Поведение бюджетов при GEPA-прогонах (verified)
При исчерпании бюджета провайдера траты останавливаются (вызовов не больше лимита), но GEPA 0.1.4 **перехватывает** ошибку reflection LM и продолжает цикл без новых кандидатов. Исключение наружу не пробрасывается — это задокументировано тестом `test_gepa_run_respects_provider_budget`.

### Модули
- `gepa_studio.types` — ModelRole (6 ролей), Modality (9 модальностей), ProviderStatus, AuthType, BudgetConfig
- `gepa_studio.registry` — KNOWN_PROVIDERS (13 провайдеров), ProviderRegistry (+ runtime register_provider)
- `gepa_studio.connections` — ConnectionConfig / ConnectionStore (CRUD независимых подключений)
- `gepa_studio.secrets` — SecretStore protocol + FileSecretStore (ключи отдельно от конфигов)
- `gepa_studio.factory` — build_provider(): рантайм-провайдер из сохранённого подключения (Custom API)
- `gepa_studio.models` — ModelRegistry (модели/роли/primary/fallback) + FailoverPolicy (deny paid auto-failover)
- `gepa_studio.providers.openai_compatible` — универсальный адаптер (sync+async, auth styles, extra headers, tenacity retry, pre-flight, маппинг ошибок)
- `gepa_studio.providers.mock` — MockProvider (детერმинированный, инъекция ошибок)
- `gepa_studio.pricing` — CostTracker (RLock, preflight+резервирование, unknown-cost block, attempts)
- `gepa_studio.gepa_bridge` — GepaReflectionLM / GepaTaskLM (протоколы GEPA)
- `gepa_studio.task` — ЭТАП 3.1 (+rev.1): TaskSpec (факты/предположения РАЗДЕЛЬНО; SOURCE_DATA хранится дословно — код/JSON с переносами; Model ID с точками не рвётся), RuleIntentAnalyzer (без придумывания, с evidence) + ProviderTaskAnalyzer (модельный анализ через переданный провайдер, строгий JSON, ошибки → AnalysisError), RuleTaskClassifier (каталог 22+2 категорий, multi-label/ambiguous/unknown), ClarificationEngine (обязательные/необязательные вопросы, без повторов), TaskPreparationService — валидация ВСЕГО пакета ответов до применения; статусы needs_clarification / incomplete / ready / analysis_failed; обязательное поле удовлетворено ТОЛЬКО фактом пользователя (предположение требует подтверждения, отказ = incomplete со списком блокеров, ready считается по всей спецификации); скрытых облачных вызовов нет
- `gepa_studio.profiles` — ModelProfileRegistry + 7 STUB-профилей
- `gepa_studio.strategies` — QUICK/PRO/DEEP с правилами заявлений об улучшении
- `gepa_studio.prompt_gen` — большой блок: генератор исходных (seed) промптов (детерминированные русские шаблоны 5 артефактов, multi-artifact, честный generation_method; модельный вариант — через внедрённого провайдера)
- `gepa_studio.experiments` — большой блок: ExperimentRunner (QUICK/PRO/DEEP; PRO/DEEP — настоящий gepa.optimize_anything; явные критерии; остановка stop_event/бюджет с фактическим учётом вызовов; UNSUPPORTED для медиа)
- `gepa_studio.storage` — большой блок: SQLite-история (tasks/runs, WAL, атомарность), экспорт md/json/txt без секретов
- `gepa_studio.app.models_api` — стабилизация: ручное управление моделями (POST/PATCH/роли/DELETE через существующий ModelRegistry, персистентность, demo read-only)
- `gepa_studio.app` — большой блок: локальное FastAPI-приложение на 127.0.0.1 (`python -m gepa_studio.app [--demo]`), защита X-Studio-Request + Origin/Host, менеджер запусков (один активный, реальная остановка), деморежим на MockProvider, русский интерфейс в app/static (4 раздела, без localStorage/CDN)

---

## API GEPA 0.1.4 — шпаргалка

### Импорты

```python
# Основные функции
import gepa                                    # gepa.optimize(...)
from gepa.optimize_anything import optimize_anything

# Конфигурация
from gepa.optimize_anything import (
    GEPAConfig, EngineConfig, ReflectionConfig,
    MergeConfig, RefinerConfig, TrackingConfig
)

# Результаты
from gepa import GEPAResult

# Stop conditions
from gepa import (
    MaxMetricCallsStopper, TimeoutStopCondition, FileStopper,
    ScoreThresholdStopper, NoImprovementStopper,
    CompositeStopper, SignalStopper
)

# Адаптеры
from gepa.adapters.default_adapter.default_adapter import DefaultAdapter
from gepa.adapters.optimize_anything_adapter.optimize_anything_adapter import OptimizeAnythingAdapter
from gepa.core.adapter import GEPAAdapter, EvaluationBatch
```

### optimize_anything (легаси API, v0.1.4)

```python
from gepa.optimize_anything import optimize_anything, GEPAConfig, EngineConfig

def evaluator(candidate: str) -> tuple[float, dict]:
    score = ...  # float, higher is better
    side_info = {"Feedback": "...", "Error": "..."}
    return score, side_info

result = optimize_anything(
    seed_candidate="text or dict[str, str]",
    evaluator=evaluator,
    objective="What to optimize for",
    background="Domain context",
    config=GEPAConfig(
        engine=EngineConfig(max_metric_calls=100),
    ),
)
print(result.best_candidate)
```

### gepa.optimize (DefaultAdapter API)

```python
import gepa

result = gepa.optimize(
    seed_candidate={"system_prompt": "..."},
    trainset=[{"input": "...", "additional_context": {}, "answer": "..."}],
    task_lm="openai/gpt-4o-mini",       # требует litellm + API key
    reflection_lm="openai/gpt-4o",      # требует litellm + API key
    max_metric_calls=50,
)
```

### Ключевые параметры EngineConfig

| Параметр | Тип | По умолчанию | Описание |
|----------|-----|-------------|----------|
| `max_metric_calls` | `int \| None` | `None` | Бюджет оценок |
| `max_reflection_cost` | `float \| None` | `None` | Бюджет стоимости (USD) |
| `run_dir` | `str \| None` | `None` | Директория для результатов |
| `seed` | `int` | `0` | Seed для воспроизводимости |
| `parallel` | `bool` | `True` | Параллельные оценки |
| `max_workers` | `int \| None` | `cpu_count` | Число воркеров |
| `cache_evaluation` | `bool` | `False` | Кэширование оценок |
| `track_best_outputs` | `bool` | `True` | Сохранять лучшие выводы |
| `use_cloudpickle` | `bool` | `True` | Сериализация через cloudpickle |
| `raise_on_exception` | `bool` | `True` | Падать при ошибках |

### Ключевые параметры ReflectionConfig

| Параметр | Тип | По умолчанию | Описание |
|----------|-----|-------------|----------|
| `reflection_lm` | `LanguageModel \| str \| None` | `"openai/gpt-5.1"` | Модель для рефлексии |
| `reflection_lm_kwargs` | `dict \| None` | `None` | Доп. аргументы для litellm |
| `skip_perfect_score` | `bool` | `False` | Пропускать идеальные scores |
| `perfect_score` | `float \| None` | `None` | Порог идеального score |
| `reflection_minibatch_size` | `int \| None` | `1/3` | Размер минибатча |
| `module_selector` | `str` | `"round_robin"` | Стратегия выбора компонента |

---

## Запуск тестов

```bash
cd D:\GEPA-Prompt-Studio-RU
.venv/scripts/python.exe -m pytest tests/ -v
```

Ожидаемый результат: **1096 passed, 3 skipped** (3 пропущены: POSIX-тесты прав файлов на Windows / Windows-only DPAPI на Linux). Состав: ядро (ЭТАП 1–3.1, провайдеры, бюджеты, эксперименты, стабилизация) + рабочий цикл (восстановление сессий, версии промптов, цепочки, bindings/выбор моделей, интеграция запусков) + серверная защита (auth, Fernet SecretStore, CLI) + UI. Сквозные проверки приложения: `scripts/e2e_check.py` — 51/51. Браузерные проверки (Playwright + Chrome): сквозной цикл (26) и путь подключения моделей с подменённым транспортом (17) — см. `docs/PROJECT_STATE.md`. Набор выполняется с блокировкой внешней сети (conftest `_no_external_network`); живые проверки — только по явному решению владельца (`--enable-live` выключен по умолчанию).

Сквозные проверки приложения: `.venv/scripts/python.exe scripts/e2e_check.py` (42 проверки: демо-сценарий, перезапуск истории, защита API). Запуск интерфейса: `powershell -File scripts\start_studio.ps1 [-Demo] [-Port 8765]` → http://127.0.0.1:8765/

---

## Что НЕ делать

1. НЕ создавать Telegram/MAX-боты, MCP-сервер, публичную регистрацию, платёжную систему и SaaS-функции. ИСКЛЮЧЕНИЕ: разрешены локальный интерфейс на 127.0.0.1 и ЗАКРЫТЫЙ серверный экземпляр для владельца на 162.141.123.187 (поручение от 2026-12-23: авторизация, HTTPS через reverse proxy, данные вне релиза, бэкап/откат; см. `docs/PROJECT_STATE.md`, `docs/SERVER_DEPLOY.md`). Внешний REST для сторонних сервисов остаётся ЭТАПОМ 4. Живые вызовы провайдеров — только по явному решению владельца; никаких автоматических проверок провайдеров при открытии приложения
2. Не устанавливать `gepa[full]` (тянет mlflow, wandb, datasets — тяжёлые зависимости)
3. Не устанавливать litellm без обоснования (не нужен: GEPA принимает callable LM)
4. Не делать платные API-вызовы без явного согласования с владельцем
5. Не генерировать видео/изображения без подтверждения бюджета
6. Не использовать локальные языковые модели и не скачивать веса
7. Не запускать Docker
8. Не изменять другие проекты на диске D:
9. Не удалять пользовательские файлы
10. Не коммитить `.env`, `.venv/`, `gepa-official/`
11. Не обновлять зависимости «до новейших» без проверки совместимости (openai держим на 2.54.0 из-за certifi/TLS-риска ветки 3.x)

---

## Стабилизация (2026-12-24, второй блок) — ЗАВЕРШЕНА

Отчёт: docs/STAGE_STABILIZATION_REPORT.md. Host проверяется для ВСЕХ запросов (403 на чужой); data_dir изолированы (ConnectionStore directory=...); CRUD: auth_header_name, явный null снимает необязательные лимиты, extra=forbid, NaN/Infinity отклоняются; stop перед каждым вызовом провайдера; строгая валидация оценок (JudgeResult: NaN/Infinity/bool/строки/вне диапазона — ошибка оценщика, не 0/1); ручное управление моделями через ModelRegistry (API models_api.py + блок «Модели» в UI; availability остаётся unknown; demo read-only). 712 тестов, E2E 51/51, два независимых ревью закрыты.

## Большой автономный блок (поручение владельца 2026-12-24) — РЕАЛИЗОВАНО

Владелец уехал и разрешил автономный блок: первая рабочая локальная версия с русским интерфейсом (запрос → анализ и уточнения → подготовленная задача → исходный промпт → режим → результат и объяснение → сохранённая история). Реализовано: локальный FastAPI + статический фронт на 127.0.0.1, генератор промптов, QUICK/PRO/DEEP на настоящем GEPA 0.1.4, SQLite-история, демонстрационный режим без ключей; работа выполнена координатором с тремя сабагентами и независимым ревью. Запрещено (соблюдалось): сервер 162.141.123.187, DNS, публичный деплой, боты, MCP, Docker, Electron, живые вызовы моделей, автозапуск Windows и изменение firewall (только 127.0.0.1). Команды запуска и подробности — docs/STAGE_BIG_BLOCK_REPORT.md.

## Следующий шаг (продолжение — см. docs/PROJECT_STATE.md)

Контрольная точка и актуальный список задач — `docs/PROJECT_STATE.md`, раздел «Продолжение работы / приёмка владельца». Кратко:

1. Сервер работает на коде `27954fa3fc6f9618e2e2d80d80ad3977cc7ae8f8` (хотфикс chunked-ответов GLM Mistral): `https://gepa-studio.cc.cd`, вход `owner`. Служба пользовательская — только `systemctl --user` (`gepa-studio.service`), не системный `systemctl`; каталог кода `~/gepa-studio/app` (симлинка `current` нет), данные `/home/botdeploy/gepa-studio-data`.
2. Текущий сценарий «Новый промпт»: сырьё/черновик → видимая модель «Модель, которая пишет промпт» → одна кнопка «Создать промпт» → при плане подтверждение → готовый промпт от модели сразу на экране без обязательных вопросов; «Улучшить» — через модель, новая версия, старые не затираются, есть diff. Офлайн-шаблон — только явная опция «Без ИИ» в «Дополнительно».
3. Живая генерация на проде уже подтверждена (`zai-glm-5-3-flash`, HTTP 200, 2489 символов, версия `source="model"`); цена подключения `0.15/0.6` указана владельцем; `unknown_cost_policy="block"` и `confirm_hash` не ослаблять.
4. Модели GLM через Mistral могут возвращать `message.content` списком чанков `thinking + text` — адаптер нормализует его в строку без thinking (`_extract_message_text`), mock E2E воспроизводит chunked-формат; после изменения парсера ответа обязателен один живой smoke-вызов по явному разрешению владельца.
5. Подключения — инлайн в зелёной карточке «Подключено», primary radio, цены per-model, роли vision/audio только по подтверждённым capabilities. Подсказки `?` (hover/focus/tap/Escape, локальный Floating UI MIT) и свёрнутые инструкции `.section-guide` — во всех разделах.
6. Первый шаг следующей сессии — дождаться финальной визуальной приёмки владельца и правок по его фидбеку, а не переписывать уже сделанное. Реальные платные вызовы — только по явному действию владельца; Hermes и чужие службы не трогать; `rm -rf`/деструктивные команды запрещены.
