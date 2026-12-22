# AGENTS.md — Инструкции для AI-агентов

## Проект

**GEPA-Prompt-Studio-RU** — русскоязычный ИИ-промпт-инженер на основе фреймворка GEPA.

**Владелец:** Павел Новопольцев
**Рабочая директория:** `D:\GEPA-Prompt-Studio-RU`
**Текущий этап:** ЭТАП 2 (Provider Manager + мультимодальная архитектура)

---

## Критические правила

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
- Провайдер без ключа — **NOT CONFIGURED**, с ключом но без живого вызова — **CONFIGURED**, и только реальный успешный вызов даёт **TESTED**. Никогда не выдавать CONFIGURED за работающий провайдер.
- Модальности провайдера: declared ≠ verified. Не утверждать поддержку image/video/audio, пока не подтверждено живым вызовом.
- Не утверждать, что промпт «улучшен экспериментально», если сравнивался только текст промпта (стратегия PRO). Утверждение об улучшении результата допустимо только для стратегии DEEP с реальной генерацией.
- Генерация видео/изображений — только после явного подтверждения бюджета владельцем.
- GigaChat/YandexGPT: проприетарные протоколы, своих адаптеров нет — статус всегда NOT CONFIGURED, не имитировать поддержку.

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
├── src\gepa_studio\        # Код студии: Provider Manager, профили, стратегии
├── tests\                  # Тесты (pytest, 99 шт.)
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
- `gepa_studio.types` — ModelRole (6 ролей), Modality (9 модальностей), ProviderStatus, BudgetConfig
- `gepa_studio.registry` — KNOWN_PROVIDERS (10 провайдеров), ProviderRegistry
- `gepa_studio.providers.openai_compatible` — универсальный адаптер (sync+async, tenacity retry, маппинг ошибок)
- `gepa_studio.providers.mock` — MockProvider (детერმинированный, инъекция ошибок)
- `gepa_studio.pricing` — CostTracker (RLock), compute_cost_usd (None при неизвестной цене)
- `gepa_studio.gepa_bridge` — GepaReflectionLM / GepaTaskLM (протоколы GEPA)
- `gepa_studio.profiles` — ModelProfileRegistry + 7 STUB-профилей
- `gepa_studio.strategies` — QUICK/PRO/DEEP с правилами заявлений об улучшении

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

Ожидаемый результат: **99 passed** (43 — ЭТАП 1, 56 — ЭТАП 2).

---

## Что НЕ делать

1. Не создавать Web UI, Telegram-бот, REST API, MCP-сервер до ЭТАПА 4–5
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

## Следующий шаг (завершение ЭТАПА 2 → ЭТАП 3)

1. Владелец выбирает первого облачного провайдера и сам добавляет ключ в `.env`
2. Провести минимальный живой тест GEPA (max_metric_calls=10, лимиты стоимости/токенов/времени)
3. Перевести выбранные профили моделей из STUB в DOCUMENTED (сверка с документацией)
4. ЭТАП 3: Intent Analyzer, Task Classifier, Clarification Engine, Prompt Generator, Task Decomposer, Evaluation Engine, Prompt Storage
