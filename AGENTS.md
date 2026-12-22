# AGENTS.md — Инструкции для AI-агентов

## Проект

**GEPA-Prompt-Studio-RU** — русскоязычный ИИ-промпт-инженер на основе фреймворка GEPA.

**Владелец:** Павел Новопольцев
**Рабочая директория:** `D:\GEPA-Prompt-Studio-RU`
**Текущий этап:** ЭТАП 1 (аудит и развёртывание ядра GEPA) — ЗАВЕРШЁН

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

### 6. Код и документация
- Код, имена функций, внутренние модули — на английском
- Пользовательский интерфейс, документация — на русском
- Не создавать фиктивные реализации будущих компонентов

---

## Структура проекта

```
D:\GEPA-Prompt-Studio-RU\
├── .venv\                  # Виртуальное окружение (не коммитить)
├── docs\                   # Документация
├── tests\                  # Тесты (pytest)
├── src\                    # Исходный код (ЭТАП 2+)
├── gepa-official\          # Клон GEPA для изучения (не коммитить)
├── .env.example            # Шаблон переменных окружения
├── .gitignore
├── AGENTS.md               # Этот файл
├── pyproject.toml
└── README.md
```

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

Ожидаемый результат: **43 passed**

---

## Что НЕ делать

1. Не создавать Web UI, Telegram-бот, REST API, MCP-сервер на ЭТАПЕ 1
2. Не устанавливать `gepa[full]` (тянет mlflow, wandb, datasets — тяжёлые зависимости)
3. Не делать платные API-вызовы на ЭТАПЕ 1
4. Не использовать локальные языковые модели
5. Не скачивать веса нейросетей
6. Не запускать Docker
7. Не изменять другие проекты на диске D:
8. Не удалять пользовательские файлы
9. Не коммитить `.env`, `.venv/`, `gepa-official/`

---

## Следующий этап (ЭТАП 2)

1. Установить `litellm` и `tenacity` для подключения облачных моделей
2. Настроить `.env` с API-ключами провайдеров
3. Реализовать Provider Manager с ролями: `reflection_model`, `task_model`, `evaluator_model`
4. Провести первый платный smoke-тест оптимизации
