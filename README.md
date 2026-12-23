# GEPA-Prompt-Studio-RU

Русскоязычный ИИ-промпт-инженер нового поколения на основе официального фреймворка GEPA.

**Владелец проекта:** Павел Новопольцев
**Рабочая директория:** `D:\GEPA-Prompt-Studio-RU`
**Текущий этап:** ЭТАП 2 — подключение облачных моделей и мультимодальная архитектура

---

## О проекте

GEPA-Prompt-Studio-RU — универсальный сервис, который принимает сырые идеи, неструктурированные запросы, технические задания, документы, код и существующие промпты, а на выходе предоставляет профессиональные оптимизированные промпты, цепочки промптов, системные инструкции для ИИ-агентов и специализированные навыки SKILL.md.

В основе сервиса лежит **GEPA** (Genetic-Pareto) — фреймворк для оптимизации текстовых артефактов с помощью LLM-рефлексии и Парето-эффективного эволюционного поиска.

### Официальные источники GEPA

- GitHub: https://github.com/gepa-ai/gepa
- Документация: https://gepa.dev/
- Быстрый старт: https://gepa.dev/guides/quickstart/
- Agent Skill: https://gepa.dev/guides/agent-skill/
- Научные статьи: https://arxiv.org/abs/2507.19457, https://arxiv.org/abs/2605.19633

---

## Текущий статус

### ЭТАП 1 (завершён)

| Компонент | Статус |
|-----------|--------|
| GEPA 0.1.4 (PyPI stable) | ✅ Установлен |
| Python 3.12.12 (virtenv) | ✅ Настроен |
| Smoke-тесты ядра (43 шт.) | ✅ Проходят |

### ЭТАП 2 (текущий, rev. 2 — по требованиям владельца 2026-12-23)

| Компонент | Статус |
|-----------|--------|
| Provider Manager (6 ролей, 9 модальностей) | ✅ Реализован |
| Каталог из 13 провайдеров (предустановленные Base URL, auth-style) | ✅ Реализован (все NOT CONFIGURED — ключей нет) |
| OpenAI-compatible адаптер + auth styles (bearer/x-api-key/custom/none) | ✅ Реализован |
| ConnectionStore: независимые подключения, CRUD, unlimited | ✅ Реализован |
| Custom API Provider (полный набор параметров) | ✅ Реализован |
| Model Registry (модели, роли, primary/fallback, disable) | ✅ Реализован |
| Запрет авто-переключения на платные fallback без одобрения | ✅ Реализован (FailoverPolicy) |
| Safe secret storage (SecretStore, без localStorage) | ✅ Реализован (PARTIAL: файл без шифрования, DPAPI — следующим шагом) |
| Бюджет: pre-flight оценка, резервирование, unknown-cost block, учёт retries | ✅ Реализован |
| GEPA bridge + сквозной mock-прогон GEPA | ✅ Пройден |
| Model Profile Registry (7 STUB-профилей) + стратегии QUICK/PRO/DEEP | ✅ Спроектированы |
| Архитектура UI-раздела «ИИ-провайдеры и модели» | ✅ Задокументирована (UI_PROVIDERS_SECTION.md) |
| Тесты всего | ✅ **208 passed** (в т.ч. 48 регрессионных rev. 3) |
| Живой тест с облачным провайдером | ⏳ PENDING — отложен владельцем до реализации UI |
| Провайдеры (все 13) | ⏳ NOT CONFIGURED |

---

## Быстрый старт

### Предварительные требования

- Windows 10/11
- Python 3.12 (установлен в `D:\Python312\`)
- Git для Windows
- uv 0.13.13+ (установлен)

### Установка

```bash
# Клонировать репозиторий (если ещё не клонирован)
cd D:\GEPA-Prompt-Studio-RU

# Создать виртуальное окружение (уже создано)
uv venv .venv --python 3.12

# Установить зависимости
uv pip install --python .venv/scripts/python.exe gepa==0.1.4 pytest
```

### Запуск тестов

```bash
.venv/scripts/python.exe -m pytest tests/ -v
```

Ожидаемый результат: **208 passed** (43 теста ЭТАПА 1 + 165 тестов ЭТАПА 2, включая 48 регрессионных проверок rev. 3).

### Проверка установки

```bash
.venv/scripts/python.exe -c "import gepa; print('GEPA OK:', gepa.__file__)"
```

---

## Структура проекта

```
D:\GEPA-Prompt-Studio-RU\
├── .venv\                  # Виртуальное окружение Python 3.12
├── docs\                   # Документация проекта
│   ├── PROJECT_ROADMAP.md     # Дорожная карта проекта
│   ├── ARCHITECTURE.md        # Архитектура будущего сервиса
│   ├── STAGE_01_REPORT.md     # Отчёт по ЭТАПУ 1
│   ├── STAGE_02_REPORT.md     # Отчёт по ЭТАПУ 2
│   ├── MULTIMODAL_RESEARCH.md # Исследование мультимодальных технологий и лицензий
│   ├── PROVIDER_MATRIX.md     # Матрица провайдеров и ролей моделей
│   ├── MODEL_PROFILES.md      # Реестр мультимодальных профилей
│   ├── UI_PROVIDERS_SECTION.md# Архитектура UI-раздела «ИИ-провайдеры и модели»
│   └── research\              # Сырые материалы исследований (3 файла)
├── src\gepa_studio\        # Исходный код студии
│   ├── types.py            # Роли, модальности, статусы, бюджеты, auth-типы
│   ├── errors.py           # Иерархия ошибок провайдеров
│   ├── pricing.py          # CostTracker: pre-flight, резервирование, unknown-cost
│   ├── registry.py         # Каталог 13 провайдеров, runtime-регистрация, роли
│   ├── connections.py      # ConnectionStore: CRUD независимых подключений
│   ├── secrets.py          # SecretStore: хранение ключей (без localStorage)
│   ├── factory.py          # build_provider: провайдер из сохранённого подключения
│   ├── models.py           # ModelRegistry + FailoverPolicy (запрет авто-failover)
│   ├── gepa_bridge.py      # Адаптеры callable LM для GEPA
│   ├── strategies.py       # QUICK / PRO / DEEP
│   ├── providers\          # base, openai_compatible, mock
│   └── profiles\           # Model Profile Registry + STUB-профили
├── scripts\                # live_test_gepa.py (сохранён; запуск — позже через UI)
├── tests\                  # Тесты (155 шт.)
│   ├── test_smoke.py              # ЭТАП 1: ядро GEPA (43)
│   ├── test_provider_manager.py   # провайдеры, роли, бюджеты, ошибки
│   ├── test_profiles_and_strategies.py
│   ├── test_gepa_integration_mock.py  # Сквозной mock-прогон GEPA
│   ├── test_connections.py        # CRUD подключений, секреты, Custom API
│   └── test_models_and_budget.py  # ModelRegistry, failover-lock, pre-flight бюджет
├── gepa-official\          # Клон официального репозитория GEPA (для изучения)
├── .env.example            # Шаблон файла переменных окружения
├── .gitignore              # Игнорируемые файлы Git
├── AGENTS.md               # Инструкции для AI-агентов
├── pyproject.toml          # Конфигурация проекта и зависимостей
└── README.md               # Этот файл
```

---

## Установленные зависимости

| Пакет | Версия | Назначение |
|-------|--------|------------|
| gepa | 0.1.4 | Ядро фреймворка оптимизации (0 зависимостей) |
| openai | 2.54.0 | Provider Manager: OpenAI-compatible адаптер (ветка 2.x выбрана осознанно: 3.x убрала certifi — риск TLS) |
| tenacity | 9.2.1 | Управляемые повторные запросы (retry-only для 429/5xx/timeout) |
| pytest | 9.2.0 | Тестирование |
| +(транзитивные) | — | pydantic, httpx, certifi, anyio, distro, jiter, tqdm и др. |

**litellm осознанно НЕ установлен:** GEPA 0.1.4 принимает callable-объекты LM (протоколы `LanguageModel` и `ChatCompletionCallable`), поэтому Provider Manager подключается к GEPA напрямую через `gepa_studio.gepa_bridge` — без тяжёлого дерева зависимостей litellm.

## Provider Manager (краткий старт)

```python
import os
from gepa_studio.registry import ProviderRegistry
from gepa_studio.types import ModelRole, BudgetConfig
from gepa_studio.gepa_bridge import as_reflection_lm, as_task_lm

os.environ["GEPA_STUDIO_PROVIDER_DEEPSEEK_API_KEY"] = "..."  # или .env
os.environ["GEPA_STUDIO_ROLE_REFLECTION_MODEL"] = "deepseek:deepseek-chat"

reg = ProviderRegistry()
provider = reg.create_for_role(ModelRole.REFLECTION, budget=BudgetConfig(max_cost_usd=1.00))
print(provider.status)  # CONFIGURED (не TESTED — живых вызовов ещё не было)

# Передача в GEPA:
# reflection_lm = as_reflection_lm(provider)
# task_lm       = as_task_lm(provider)
```

Статусы честные: NOT CONFIGURED → CONFIGURED → TESTED (только после реального живого вызова). GigaChat и YandexGPT требуют собственных адаптеров (проприетарные протоколы) и пока всегда NOT CONFIGURED.

Подробности: [docs/PROVIDER_MATRIX.md](docs/PROVIDER_MATRIX.md), [docs/MODEL_PROFILES.md](docs/MODEL_PROFILES.md), [docs/MULTIMODAL_RESEARCH.md](docs/MULTIMODAL_RESEARCH.md).

---

## API GEPA (краткий обзор)

### optimize_anything — оптимизация любого текстового артефакта

```python
from gepa.optimize_anything import optimize_anything, GEPAConfig, EngineConfig

def evaluator(candidate: str) -> tuple[float, dict]:
    score = run_my_system(candidate)
    return score, {"Feedback": "diagnostic info"}

result = optimize_anything(
    seed_candidate="initial prompt",
    evaluator=evaluator,
    objective="Improve the prompt",
    config=GEPAConfig(engine=EngineConfig(max_metric_calls=100)),
)
print(result.best_candidate)
```

### gepa.optimize — оптимизация промптов с DefaultAdapter

```python
import gepa

trainset = [
    {"input": "What is 2+2?", "additional_context": {}, "answer": "4"},
]

result = gepa.optimize(
    seed_candidate={"system_prompt": "You are a helpful assistant."},
    trainset=trainset,
    task_lm="openai/gpt-4o-mini",       # Requires API key
    reflection_lm="openai/gpt-4o",      # Requires API key
    max_metric_calls=50,
)
```

---

## Дорожная карта

Подробная дорожная карта находится в [docs/PROJECT_ROADMAP.md](docs/PROJECT_ROADMAP.md).

**ЭТАП 1** (завершён): Аудит, развёртывание и проверка ядра GEPA
**ЭТАП 2** (текущий): Provider Manager, мультимодальная архитектура, исследования
**ЭТАП 3**: Компоненты Intent Analyzer, Task Classifier, Prompt Generator, Evaluation Engine, Prompt Storage
**ЭТАП 4**: REST API и MCP Server
**ЭТАП 5**: Web UI и Telegram Bot

---

## Безопасность

- API-ключи хранятся в `.env` (не коммитится в Git)
- `.env` добавлен в `.gitignore`
- Секреты не выводятся в консоль, логи и отчёты

---

## Лицензия

Проект использует GEPA (MIT License). См. [gepa-official/LICENSE](gepa-official/LICENSE).
