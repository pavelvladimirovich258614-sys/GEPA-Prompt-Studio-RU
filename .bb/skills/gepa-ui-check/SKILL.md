---
name: gepa-ui-check
description: Проверка интерфейса GEPA Studio через Playwright и реальный Chrome (BB Browser Automation не работает на win32-x64), темы день/ночь/система, мобильная 380px, отсутствие утечек ключей. Использовать при любых изменениях UI, CSS, тем или пользовательских сценариев.
---

# Проверка интерфейса GEPA Studio (Playwright + реальный Chrome)

## 1. Известное ограничение BB Browser Automation
Встроенный BB Browser Automation на native Windows x64 падает с ошибкой
`DevBrowser has no runtime for win32-x64`. Не пытаться чинить DevBrowser — сразу
использовать Playwright + реальный установленный Chrome (`channel="chrome"`,
fallback на `msedge` при недоступности Chrome).
Для Node-скриптов: `NODE_PATH=/d/npm-global/node_modules node ...` (если playwright
не виден локально). Для Python — окружение проекта (`.venv`).

## 2. Правило тестовых данных
- UI-тесты с вводом ключей и добавлением моделей гонять ТОЛЬКО против ЛОКАЛЬНОГО инстанса
  GEPA Studio на свободном порту с временным `--data-dir` (`tempfile.mkdtemp`/`.test_tmp/...`)
  и локальным mock OpenAI-совместимым сервером (`scripts/e2e/mock_openai.py`).
- На проде — только read-only проверки и согласованные сценарии владельца, без траты
  платных токенов и без создания мусорных карточек.
- Все дочерние процессы (mock, сервер, браузер) гасить в `finally`.

## 3. Обязательная матрица проверок
- Темы: «Ночная», «Дневная», «Как в системе» — включая `page.emulate_media(color_scheme="dark"/"light")`
  с живым переключением ОС без перезагрузки страницы (тема следует за ОС при preference=system).
- Ширины: 1280px и 380px; проверка `document.documentElement.scrollWidth <= window.innerWidth + 1`.
- Отсутствие FOUC: `data-theme` и тёмный фон `body` сразу на `DOMContentLoaded` до `load`.
- `localStorage.length === 0` и `sessionStorage.length === 0` (плюс grep по static — 0 совпадений).
- Нативный `<select>` наследует `color-scheme` (`getComputedStyle(select).colorScheme`).
- Маска ключа вместо полного ключа: после ввода ключа его подстроки нет в `document.documentElement.outerHTML`.
- Консоль: `pageerror` = 0; осмысленно различать фоновые 401 и реальные ошибки.

## 4. Куда сохранять скриншоты
`docs/assets/screenshots/` — уникальные осмысленные имена с префиксом задачи
(`master-cards-*`, `master-themes-*`, `master-prompt-*`, `master-review-r*`),
чтобы параллельные проверяющие не перезаписывали файлы друг друга.
Отдельно проверять глазами ключевые снимки (дневная/ночная, зелёная карточка «Подключено»).
