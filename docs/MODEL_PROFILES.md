# MODEL_PROFILES.md — Реестр мультимодальных профилей моделей

**Проект:** GEPA-Prompt-Studio-RU
**ЭТАП:** 2
**Дата:** 2026-12-23

---

## Назначение

Model Profile Registry описывает **целевые модели** (те, для которых мы сочиняем промпты — генераторы изображений/видео/аудио, VLM, chat-модели), а не LLM-провайдеров Provider Manager. Профиль фиксирует, как правильно составлять промпт под конкретную модель.

## Статусы профилей

| Статус | Значение |
|--------|----------|
| **STUB** | Структурная заготовка. Поля НЕ проверены по документации. Не является заявлением о поддержке. |
| **DOCUMENTED** | Поля сверены с официальной документацией модели. |
| **TESTED** | Поля подтверждены реальным вызовом генерации. |

На этом этапе все профили — **STUB**. Перевод в DOCUMENTED/TESTED требует отдельной работы с документацией и (для TESTED) подтверждения бюджета на генерацию.

## Поля профиля

Каждый профиль (`ModelProfile` в `src/gepa_studio/profiles/base.py`) содержит:
- `profile_id`, `model_id` — идентификаторы;
- `purpose` — назначение;
- `input_kinds` — допустимые входы (text/image/video/audio/document);
- `prompt_format` — формат промпта;
- `supported_languages` — поддерживаемые языки;
- `composition_rules` — правила композиции;
- `motion_rules` — правила движения (для видео);
- `supported_parameters` — поддерживаемые параметры;
- `limitations` — ограничения;
- `negative_prompt_support` + `negative_prompt_notes` — наличие/формат negative prompt;
- `docs_url` — ссылка на официальную документацию;
- `profile_date` — дата актуальности профиля;
- `profile_version` — версия профиля;
- `status` — STUB/DOCUMENTED/TESTED.

## Профили-заготовки (все STUB, версия 0.1.0, дата 2026-12-23)

| # | profile_id | Категория | Входы | Negative prompt | Примечание |
|---|-----------|-----------|-------|-----------------|------------|
| 1 | `stub-text-chat` | Универсальный текстовый промпт | text | нет | Шаблон для любого OpenAI-compatible chat |
| 2 | `stub-text-to-image` | Генерация фотографий | text | да | Порядок: subject→attributes→action→environment→style→tech |
| 3 | `stub-image-edit` | Редактирование фотографий | text+image | нет | «Измени X на Y, остальное сохрани» |
| 4 | `stub-text-to-video` | Генерация видео | text | да | Motion/camera rules по мотивам TIDE/Wan |
| 5 | `stub-image-to-video` | Оживление фотографий | text+image | да | Описываем только движение |
| 6 | `stub-image-captioning` | Обратный промпт-инжиниринг по фото | image+text | нет | Структурированный вывод: subject/style/camera/lighting |
| 7 | `stub-audio-generation` | Музыка, голос, звуковые эффекты | text | нет | Жанр/темп/настроение/инструменты/длительность |

**Чего нет (осознанно):** профиля video-to-prompt (обратный инжиниринг по видео) — зрелых источников с подтверждённой лицензией не найдено (см. MULTIMODAL_RESEARCH.md §2.12); профиль появится после выбора целевой модели.

## Правила работы с профилями

1. Профиль со статусом STUB нельзя использовать для заявлений о поддержке модели.
2. Перед реальной генерацией изображения/видео профиль целевой модели должен быть переведён в DOCUMENTED, а бюджет генерации — подтверждён владельцем (стратегия DEEP).
3. Поддержка модальностей провайдера проверяется отдельно через `CapabilitySet` Provider Manager — профиль целевой модели и возможности провайдера — разные реестры.

## Код

```
src/gepa_studio/profiles/
├── base.py      — ModelProfile, InputKind, ProfileStatus
├── registry.py  — ModelProfileRegistry (register/get/find_by_input/find_by_model)
└── stubs.py     — STUB_PROFILES (7 заготовок)
```

Тесты: `tests/test_profiles_and_strategies.py` (валидация полей, честность статусов, поиск по модальности).
