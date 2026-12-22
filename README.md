# GEPA-Prompt-Studio-RU

Русскоязычный ИИ-промпт-инженер нового поколения на основе официального фреймворка GEPA.

**Владелец проекта:** Павел Новопольцев
**Рабочая директория:** `D:\GEPA-Prompt-Studio-RU`
**Текущий этап:** ЭТАП 1 — аудит, развёртывание и проверка ядра GEPA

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

## Текущий статус (ЭТАП 1)

| Компонент | Статус |
|-----------|--------|
| GEPA 0.1.4 (PyPI stable) | ✅ Установлен |
| Python 3.12.12 (virtenv) | ✅ Настроен |
| Импорт пакета `gepa` | ✅ Работает |
| API `optimize_anything` | ✅ Доступен |
| API `gepa.optimize` | ✅ Доступен |
| Конфигурационные классы | ✅ Доступны |
| Stop conditions (бюджет) | ✅ Доступны |
| Сохранение результатов | ✅ Доступно |
| Smoke-тесты (43 шт.) | ✅ Проходят |
| Полный цикл оптимизации | ⏳ Требует cloud API (ЭТАП 2) |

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
│   ├── PROJECT_ROADMAP.md  # Дорожная карта проекта
│   ├── ARCHITECTURE.md     # Архитектура будущего сервиса
│   └── STAGE_01_REPORT.md  # Отчёт по ЭТАПУ 1
├── tests\                  # Тесты
│   └── test_smoke.py       # Smoke-тесты ядра GEPA (43 теста)
├── src\                    # Исходный код (зарезервировано для ЭТАПА 2+)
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
| pytest | 9.2.0 | Тестирование |
| colorama | 0.4.6 | Зависимость pytest (Windows) |
| iniconfig | 2.3.1 | Зависимость pytest |
| packaging | 26.4 | Зависимость pytest |
| pluggy | 1.7.0 | Зависимость pytest |
| pygments | 2.21.1 | Зависимость pytest |

**Важно:** Ядро GEPA не имеет обязательных зависимостей. Для работы с облачными моделями (ЭТАП 2) потребуется установить `litellm` и `tenacity`.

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

**ЭТАП 1** (текущий): Аудит, развёртывание и проверка ядра GEPA — **ЗАВЕРШЁН**
**ЭТАП 2**: Подключение облачных моделей (litellm, провайдеры)
**ЭТАП 3**: Разработка компонентов Intent Analyzer, Task Classifier, Prompt Generator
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
