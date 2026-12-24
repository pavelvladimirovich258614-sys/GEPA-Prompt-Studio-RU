# PROJECT_STATE.md — контрольная точка

**Закрытие сессии:** 2026-12-24 (UTC 16:20; локально вечер 2026-12-24). Документ закрытия — этот docs-коммит; он не меняет runtime-код, деплой и перезапуск службы не требовались.
**Ветка:** `main`
**Кодовый релиз на проде:** `46e3a56af04b36ee9f9fe2a3a3ac82e174536ed1` (== серверный `git rev-parse HEAD` == `cat ~/gepa-studio/current_release`); функциональный коммит `27b9e418af64ac8b8c0cd6648acd75b881930324` (на сервере развёрнут именно `46e3a56...`, включающий docs-контрольную точку предыдущего шага).
**Текущий HEAD репозитория:** проверять `git rev-parse HEAD` — после push это docs-коммит закрытия сессии (код не меняет; `git rev-parse HEAD == git rev-parse origin/main`).
**Сервер:** пользовательский systemd `gepa-studio.service` (`systemctl --user`, НЕ системный `systemctl`), `systemctl --user is-active` = active, PID на 2026-12-24 16:20 UTC = `1695939` (проверять фактический через `systemctl --user show -p MainPID gepa-studio.service`), домен `https://gepa-studio.cc.cd`, вход `owner` (`/login`), каталог кода `~/gepa-studio/app` (симлинка `current` НЕТ), данные `/home/botdeploy/gepa-studio-data` (0700).
**Живые запросы к моделям при проверке:** не выполнялись (0 платных запросов; использовался локальный mock OpenAI-совместимого провайдера). Облачный режим на сервере включён (`--enable-live`), но обращение к провайдеру — только по явному действию владельца.
**Приёмка владельцем:** технические проверки и независимые ревью пройдены (см. ниже); **удобство нового интерфейса владелец Павел ещё не проверял** — решение за владельцем.

---

## Продолжение работы / приёмка владельца

### Что реализовано на этом этапе (2026-12-24, факт)

1. **Карточки подключений** (`src/gepa_studio/app/static/app.js`, `index.html`, `styles.css`; backend `src/gepa_studio/app/models_api.py`, `src/gepa_studio/app/main.py`):
   - одна карточка = одно подключение из `ConnectionStore`; зелёный статус «Подключено» / класс `.is-connected` + бейдж `.status-pill.is-connected` прямо на месте;
   - «Изменить» раскрывает `.card-inline-editor` ВНУТРИ этой же карточки, без прокрутки к верхней форме и без копии внизу; после сохранения карточка обновляется на месте;
   - редактирование существующей карточки без повторного ввода ключа (пустое поле ключа использует сохранённый ключ в `SecretStore`);
   - выбор моделей — явный JS `Set` выбранных `model_id`, счётчик «Выбрано: N» и удаляемые чипсы (включая скрытые фильтром); фильтр только скрывает строки и не сбрасывает выбор;
   - primary задаётся только явным radio `name="primary-model-..."` (никакого автовыбора по первой строке/DOM-порядку); ручной Model ID + Enter добавляет модель сразу (trim, без дублей, primary — если ещё не выбран);
   - per-model цена/контекст: `ModelPatchBody` расширен `price_input_per_1m`, `price_output_per_1m`, `context_window`, `context_source`; `exclude_unset=True`, validate-then-apply, 422 на невалидные значения; PATCH одной цены не затирает другие поля/модели; тариф подключения не перезаписывается; цены не наследуются от чужой модели (`resolve_model_tariff`);
   - роли: 4 текстовые (`task_model`, `reflection_model`, `evaluator_model`, `prompt_generator_model`) — на выбранной основной модели; `vision_model`/`audio_model` — только при подтверждённых capabilities у конкретной модели; старое «6 ролей на одну модель» снято;
   - каталог `/api/providers` отдаёт `connected`/`connection_id` по реальным подключениям `ConnectionStore`, а не по env-переменным; кнопка «Настроить» открывает инлайн-редактор существующей карточки без дубликата;
   - удаление подключения чистит его модели из реестра (без сирот).
2. **Темы «Как в системе / Дневная / Ночная»** (`static/styles.css`, `static/theme.js`, `index.html`, `main.py`):
   - `styles.css` на CSS-токенах (тёмная база `:root` + `[data-theme="light"]`), `color-scheme` для нативных select/скроллбаров;
   - `static/theme.js` (`window.GepaTheme`) хранит тему в cookie `gepa_theme` (SameSite=Lax, Secure на https) + серверные `GET/PUT /api/ui/preferences` (`data_dir/ui_preferences.json`, атомарная запись);
   - inline anti-FOUC скрипт в `<head>` строго до CSS; НИКАКОГО `localStorage`/`sessionStorage`; живое следование `prefers-color-scheme` без перезагрузки.
3. **Мастер «Новый промпт» на одном экране** (`index.html`, `app.js`, `task/service.py`):
   - примеры текста задачи в `placeholder` (value поля пустое); «Вид анализа» и служебные параметры — в свёрнутом «Дополнительно»;
   - ввод задачи → «Разобрать задачу» → уточняющие вопросы на этом же экране → «Ответить и продолжить» → готовый промпт сразу на этом же экране; ответы попадают в `user_facts`, не в `assumptions`; TaskSpec валиден/ready;
   - карточка «Промпт готов»: «Скопировать» → «Скопировано»; «Улучшить» через основную модель создаёт новую версию (старые не затираются), при объявленной цене >0 — `.budget-confirm` с `confirm_hash`; «Сохранить» → версия/статус «Сохранено»; ID задачи — только в свёрнутом «Дополнительно»;
   - бюджетные защиты сохранены: `unknown_cost_policy="block"`, `confirm_hash`; текст-тупик «следующий подэтап» убран полностью (включая историю, `src/gepa_studio/task/service.py`).
4. **Проектные навыки BB и инструкции:** `.bb/AGENTS.md`, `.bb/skills/gepa-release/SKILL.md`, `.bb/skills/gepa-ui-check/SKILL.md`, `.bb/skills/gepa-connections-ux/SKILL.md`; `bb skill list --project "$BB_PROJECT_ID" --environment "$BB_ENVIRONMENT_ID" --json` находит все 3 навыка.

### Результаты проверок (прогон 2026-12-24)

- `./.venv/Scripts/python.exe -m pytest -p no:cacheprovider -q`: **1155 passed, 3 skipped** (3 — платформенные POSIX/Windows).
- `./.venv/Scripts/python.exe scripts/e2e_check.py`: **51/51**.
- `./.venv/Scripts/python.exe scripts/e2e/test_master_ux.py --strict-ui`: **PASS 19 / FAIL 0 / SKIP 0** (smoke 11 + S1–S8; реальный Chrome/Playwright, локальный mock OpenAI, без сети/платежей).
- `node --check src/gepa_studio/app/static/app.js` и `theme.js`: OK; grep `localStorage|sessionStorage` по `src/gepa_studio/app/static/`: **0**; grep «следующий подэтап» по `src/`: **0**.
- Независимые ревьюеры: RB (безопасность бэкенда) — 0 BLOCKER; R1 (карточки/безопасность) — 16/16 E2E + 20/20 edge-cases, найден и исправлен 1 BLOCKER (кнопка повторного сохранения оставалась disabled); R2 (дизайн/темы) — 30 проходов темы×ширины×вкладки, найдены и исправлены 1 BLOCKER (`null` в карточках вопросов) + контраст подписей цен; R3 (Новый промпт/деплой) — S1,S4,S7,S8 15/15, найден и исправлен 1 BLOCKER («следующий подэтап» в истории). Все три BLOCKER перепроверены после исправлений.
- Скриншоты E2E: `docs/assets/screenshots/master-*.png` (19 файлов: карточки, темы dark/light 1280/380, мастер «Новый промпт» пустой/вопросы/готовый).

### Прод-данные после разовой зачистки (2026-12-24 16:15 UTC)

- Удалены ТОЛЬКО пустые дубли: `96c7c54be765` и `85e086d24039` (их секреты удалены вместе с ними, `ConnectionStore.delete` привязан к `connection_id`).
- Осталось ровно одно подключение Mistral `7c8bba819a52` (ключ сохранён в SecretStore — `secrets.json` содержит только id `7c8bba819a52`).
- `default_model` и primary этого подключения = `zai-glm-5-3-flash` (`context_window=1048576`); на нём 4 текстовые роли (`task_model`, `reflection_model`, `evaluator_model`, `prompt_generator_model`).
- `codestral-2508` оставлен в списке моделей подключения, но НЕ primary и без ролей; `vision_model`/`audio_model` не назначены на текстовую модель.
- Цена `zai-glm-5-3-flash` = `None` (провайдер Mistral не отдаёт цены через `/models`; не выдумывалась). До ввода цены владельцем в карточке платные вызовы по ней блокируются `unknown_cost_policy="block"` — это намеренная защита.
- Восстановление данных при необходимости (НЕ выполнялось): `systemctl --user stop gepa-studio.service` → распаковать нужный архив из `/home/botdeploy/gepa-studio-backups/` в `/home/botdeploy/gepa-studio-data` с сохранением прав (`chmod 700` каталог, `secrets.key`/`secrets.json` 600) → `systemctl --user start gepa-studio.service` → проверить `GET /login` (200) и `/api/state` без входа (401) + валидную сессию. Бэкапы:
  - `/home/botdeploy/gepa-studio-backups/gepa-data-20261224T161443Z-pre-cleanup.tar.gz` (до зачистки);
  - `/home/botdeploy/gepa-studio-backups/gepa-data-20261224T161636Z-deploy-46e3a56a.tar.gz` (после финального деплоя).
  Наличие проверено `ls -lh /home/botdeploy/gepa-studio-backups/` 2026-12-24 16:20 UTC; ничего не удалялось.

### Hermes (проверено 2026-12-24 16:20 UTC, до/после не менялся)

- `psycholog-bot` — system `active` (user `inactive`).
- `support-bot` — user `active` (system `inactive`).
- `hermes-proxy` — system `failed` (user `inactive`) — предсуществующее состояние, проектом не затрагивалось.

### Открытые вопросы / Следующий шаг (приёмка владельца)

1. Приёмка UX владельцем Павлом на `https://gepa-studio.cc.cd` (Ctrl+F5): одна зелёная карточка Mistral с основной `zai-glm-5-3-flash` → «Изменить» внутри карточки → темы в шапке → «Новый промпт» на одном экране.
2. Владелец вводит цену за 1M токенов (вход/выход) для `zai-glm-5-3-flash` через поля «Цена не указана» в карточке — только после этого можно проверять живую генерацию/«Улучшить» и получение честного статуса TESTED (живой вызов реальной модели — только по явному действию владельца или с его согласия, с контролем бюджета).
3. Известные ограничения, не блокирующие UX: Mistral не отдаёт цены через `/models` (нужны ручные цены или пополнение `MODEL_PRICES` при наличии достоверного тарифа от владельца); сабагент W3 завис на approval `rm -rf` и был заменён работой координатора; BB Browser Automation на Windows x64 не работает (`DevBrowser has no runtime for win32-x64`) — использовать Playwright + Chrome по навыку `gepa-ui-check`.

### Архив предыдущего этапа (не текущий путь)

Предыдущий этап «простое подключение: выбрать провайдера → автозаполнение → ключ → Проверить подключение / Получить модели → роли» заменён карточками с инлайн-редактором и явным primary radio; требования «Требования 1–2» прошлой сессии выполнены в объёме, указанном выше. Историю коммитов и старые описания не переписываем.

### Стартовый промпт новой сессии (скопировать в новый тред BB)

```text
Продолжи GEPA-Prompt-Studio-RU в D:\GEPA-Prompt-Studio-RU. Сначала прочитай AGENTS.md (обновлённый), .bb/AGENTS.md и docs/PROJECT_STATE.md; применяй проектные навыки gepa-release, gepa-ui-check, gepa-connections-ux (лежат в .bb/skills/ и доступны как slash-команды).

Актуальное состояние: прод https://gepa-studio.cc.cd развёрнут на code SHA 46e3a56af04b36ee9f9fe2a3a3ac82e174536ed1 (функциональный коммит 27b9e418af64ac8b8c0cd6648acd75b881930324), служба пользовательская systemctl --user gepa-studio.service (проверять только --user, не системный systemctl), маркер релиза ~/gepa-studio/current_release, данные /home/botdeploy/gepa-studio-data. Последний docs-тег контрольной точки: checkpoint-2026-12-25-connections-themes-prompt (проверить git ls-remote --tags origin). На проде ровно одна карточка Mistral 7c8bba819a52 с primary zai-glm-5-3-flash (context_window=1048576), 4 текстовые роли; codestral-2508 без primary и без ролей; цена zai-glm-5-3-flash = None (неизвестна). Ждём решения/приёмки владельца Павла. Не переделывать уже принятые решения и не создавать дубли подключений.

Правила безопасности: Hermes (psycholog-bot, support-bot, hermes-proxy) НЕ трогать; ключи и пароли не печатать; никакого localStorage/sessionStorage и CDN; unknown_cost_policy="block" и confirm_hash не ослаблять; не выполнять `rm -rf`, `git reset --hard` и подобные разрушительные команды; коммиты/пуш/деплой/правку прод-данных делает только координатор и аккуратно, по поручению владельца.

Первый шаг: дождаться приёмки владельца; после его ввода цены zai-glm-5-3-flash проверить живой сценарий (модельная генерация/«Улучшить», честный статус TESTED), а не переделывать уже сделанное.
```

---

## Что завершено (изменения этого блока)

- **Рабочий цикл, часть 2–3 (`3c25017`, `d2fbf14`, `5b0f627`):**
  - восстановление сессий задач после перезапуска (подтверждено браузером и тестами);
  - версии промпта: генерация → ручная правка → новая версия → сравнение →
    восстановление → экспорт; запуск ссылается на неизменяемую версию
    (`prompt_version_id` фиксируется в params запуска);
  - цепочки: создание/редактирование/проверка/запуск через общий `RunManager`
    (один активный запуск, stop, бюджет, история, шаги с результатами/ошибками,
    явное «Продолжить с выполненных» = `resume: true`);
  - выбор пары `(connection_id, model_id)` на роль (QUICK/PRO/DEEP), проверка
    enabled/адаптера/цены именно модели, подтверждение плана по `confirm_hash`;
  - неизвестная цена блокирует запуск (не считается бесплатной); при объявленной
    цене > 0 — обязательное подтверждение; повтор платных шагов не автоматический;
  - облачный путь включён через существующую фабрику `build_provider`
    (живой гейт `--enable-live` / `GEPA_STUDIO_ENABLE_LIVE=1` по умолчанию
    выключен; доказано тестами с подменённым транспортом `httpx.MockTransport`,
    включая реальный GEPA PRO без сети);
  - `interrupted` для запусков, прерванных перезапуском процесса; явный
    `POST /api/runs/{id}/rerun`.
- **Серверная защита (`091e9e4`, интеграция `5b0f627`):**
  - авторизация: `GET /login`, `POST /api/auth/login|logout`, `GET /api/auth/status`,
    PBKDF2-хеш пароля, HMAC-токен в HttpOnly/SameSite=Strict cookie (Secure при HTTPS);
    все закрытые страницы и API требуют вход; публичный режим без авторизации не стартует;
  - серверный SecretStore: `FernetFileSecretStore` (шифрование, ключ 0600, каталог
    0700, без plaintext-fallback), `server_secret_store`; `default_secret_store`
    на Linux по-прежнему RAISES (без молчаливого plaintext);
  - CLI: `--data-dir`, `--public-url`, `--allowed-hosts`, `--secret-store`,
    `--hash-password`; `proxy_headers` только при публичном URL; хост всегда 127.0.0.1;
  - Host/Origin защита сохранена; `--public-url` добавляет домен/его origin,
    посторонние Host/Origin получают 403; CORS `*` не используется.
- **Интерфейс (`db74997`, фиксы `9096a19`):**
  - подтверждение плана запуска, выбор моделей по ролям режима, версии промпта
    (редактор/сравнение/восстановление/экспорт), цепочки (запуск/stop/продолжить/
    шаги), история (статусы, метка цепочки, повтор), вход/выход, узкий экран;
  - найдены и исправлены живой браузерной проверкой: «Создать по задаче» без
    `autodecompose: true` (400) и PUT цепочки с runtime-полями шагов (400).
- **Серверный деплой (закрытый экземпляр на 127.0.0.1:8765):**
  - `botdeploy@162.141.123.187`: `~/gepa-studio/app` (git), `~/gepa-studio/venv`
    (`python3 -m venv --system-site-packages`, `pip install -e .`),
    `~/gepa-studio/env` (0600), `~/gepa-studio-data/` (0700),
    `~/gepa-studio-backups/` (0700);
  - служба `systemd --user`: `gepa-studio.service` (Linger=yes у botdeploy),
    запуск без `--enable-live`, авторизация включена, данные вне релиза;
  - скрипты: `scripts/server/deploy.sh`, `backup.sh`, `rollback.sh`,
    `healthcheck.sh`, `gepa-studio.service`, `nginx-gepa-studio.conf`;
  - откат и повторный деплой проверены на живой службе; данные переживают
    перезапуск службы и откат кода.

- **Внешний HTTPS и приёмка (2026-12-23, root-шаг выполнен владельцем):**
  - установлены `nginx` 1.24.0 и `certbot` 2.9.0 (только новые пакеты,
    0 обновлений общих зависимостей); сертификат Let's Encrypt на
    `gepa-studio.cc.cd` действителен до 23.03.2027; `certbot.timer` активен,
    `certbot renew --dry-run` (только домен GEPA) пройден;
  - `/etc/nginx/sites-available/gepa-studio` + snippet
    `gepa-studio-ssl.conf`, `/var/www/gepa-studio-acme/`; deploy-hook
    перезагрузки nginx реагирует только на сертификат GEPA;
  - `scripts/server/setup_https_root.sh` доработан и проверен симуляцией:
    сохранена ручная правка с прода (проверка Candidate без раннего `grep -q`),
    разбор вывода APT не зависит от локали (`LC_ALL=C`), ожидание ACME после
    reload — до 15 попыток с проверкой содержимого, `systemctl enable nginx`,
    восстановление после частичной установки (стоковый nginx без чужих сайтов);
  - **службы Ермеса не затронуты**: снимок состояния `psycholog-bot` (active,
    тот же PID), `hermes-proxy` (failed, как и до root-шага), `support-bot`
    (active) до/после совпал; их конфиги/данные/порты скрипт не читает и не меняет.

- **Карточки подключений, темы и мастер «Новый промпт» (2026-12-24; коммит `27b9e418af64ac8b8c0cd6648acd75b881930324`):**
  - `.bb/AGENTS.md` и проектные навыки `gepa-release`, `gepa-ui-check`,
    `gepa-connections-ux` (проверены `bb skill list`); флот сабагентов:
    W1 (backend/API), W2 (CSS/темы), W3 (mock+Playwright; тред остановлен после
    зависания на approval, скрипты и smoke доведены координатором), RB
    (ревью безопасности), R1–R3 (ревью карточек/дизайна/мастера/деплоя);
  - карточки: одна карточка = одно подключение из ConnectionStore, зелёный
    статус «Подключено»/`.is-connected`, инлайн-редактор ВНУТРИ карточки без
    скролла к верхней форме, выбор моделей через явный `Set`, фильтр не сбрасывает
    выбор, счётчик и чипсы выбранных, primary — только явный radio
    `name="primary-model-..."`, ручной Model ID по Enter, per-model PATCH цены
    (`price_input_per_1m`/`price_output_per_1m`) с бейджем «Цена не указана»;
    сохранение существующей карточки без повторного ввода ключа (пустое поле
    использует сохранённый ключ); удаление подключения чистит его модели;
  - backend: `ModelPatchBody` расширен ценой/контекстом (422 на мусор,
    validate-then-apply, не трогает другие поля/модели, тариф подключения не
    перезаписывается); `_apply_saved_connection_roles` — 4 текстовые роли на
    primary, vision/audio только при подтверждённых capabilities (старое
    «6 ролей» снято); `GET/PUT /api/ui/preferences` (тема system/light/dark,
    атомарная запись `ui_preferences.json`); `/api/providers` отдаёт
    `connected`/`connection_id` из ConnectionStore (не env);
  - темы: CSS-токены (тёмная база + `[data-theme="light"]`), `color-scheme`,
    `theme.js` (cookie `gepa_theme` + серверная тема, живое следование ОС,
    без localStorage/sessionStorage), inline anti-FOUC скрипт в `<head>`,
    переключатель «Как в системе/Дневная/Ночная» в шапке;
  - мастер «Новый промпт» на одном экране: поле задачи с примером в
    `placeholder` (value пустое), «Вид анализа» в свёрнутом «Дополнительно»,
    вопросы уточнений с полями и «Ответить и продолжить», ответы → `user_facts`
    (не assumptions), готовый промпт сразу на экране («Скопировать» →
    «Скопировано», «Улучшить» через основную модель с `confirm_hash` и
    `.budget-confirm`, «Сохранить» → новая версия/статус «Сохранено»), ID задачи
    только в свёрнутом «Дополнительно»; текст «следующий подэтап» удалён из
    выдачи (`task/service.py`);
  - проверки: `pytest -p no:cacheprovider -q` — **1155 passed, 3 skipped**;
    `scripts/e2e_check.py` — **51/51**; `scripts/e2e/test_master_ux.py
    --strict-ui` — **19/19** (smoke 11 + S1–S8, реальный Chrome/Playwright,
    mock OpenAI); скриншоты — `docs/assets/screenshots/master-*.png`;
  - прод: задеплоен `27b9e418...`; бэкап перед зачисткой —
    `/home/botdeploy/gepa-studio-backups/gepa-data-20261224T161443Z-pre-cleanup.tar.gz`;
    удалены только пустые дубли `96c7c54be765` и `85e086d24039` (их секреты
    удалены вместе с ними); оставлено одно подключение `7c8bba819a52` с ключом
    в SecretStore, `default_model`/primary = `zai-glm-5-3-flash` (ctx=1048576),
    4 текстовые роли на нём, `codestral-2508` остаётся в списке без primary и
    без ролей; цена `zai-glm-5-3-flash` не выдумывалась (неизвестна → блокировка);
    Hermes-сервисы не изменены (`psycholog-bot` system active,
    `support-bot` user active, `hermes-proxy` system failed как и до).
- **Простое подключение модели (2026-12-24; коммит `40944857bb54931abac150cc7ca65d9f2e218f98`):**
  - исправлено устаревание состояния: `loadProvidersSection` перечитывает
    `GET /api/state`, ошибки живого гейта в проверке/загрузке моделей тоже
    перечитывают состояние; причина недоступности кнопок показана крупным
    блоком рядом с ними; добавлена заметная кнопка «Обновить состояние»;
  - `POST /api/connections/test`: проверка Base URL + ключа БЕЗ сохранения
    в `connections.json`/SecretStore (ключ — только в памяти процесса и только
    на введённом Base URL; ответ не содержит ключ; для существующего
    подключения пустое поле ключа использует уже сохранённый ключ); известный
    провайдер определяется по Base URL (auth/заголовки из каталога), иначе
    custom/bearer; запрос — один GET /models через существующий адаптер и
    изолированный metadata-трекер (`max_calls=1`, небиллинговый);
  - адаптер: `list_model_details()` / `alist_model_details()` возвращают
    реальные метаданные ответа API (`context_window` из `context_length`,
    `max_context_length`, `max_context_tokens`, `context_window` и др., цены
    per-1M/OpenRouter pricing/per-token, возможности, прочие поля);
    `list_models()` сохранён для совместимости;
  - `ModelEntry` хранит `context_window`/`context_source`/цены/`price_source`/
    `capabilities`/`metadata` на уровне КОНКРЕТНОЙ модели (обратная
    совместимость загрузки старых `models.json`); контекст модели реально
    передаётся в `ProviderConfig`/провайдер и проверяется в preflight; цена
    резолвится через `resolve_model_tariff` (цена модели из API/каталога →
    тариф подключения только для его default-модели → `price_for_model`),
    тариф default-модели не наследуется другой моделью;
  - `POST /api/connections/save`: сохраняет подключение (ключ — в существующий
    SecretStore) и выбранные модели с метаданными; первая/отмеченная модель
    становится `is_primary=True`, получает технические роли и автоматически
    подставляется в модельную генерацию промпта; другая модель не назначается;
    `availability` остаётся `unknown`; `unknown_cost_policy="block"` и
    подтверждение плановой стоимости не ослаблены;
  - UI: на виду только Base URL, API-ключ и «Тест подключения»; после теста —
    список с поиском, чекбоксами, контекстом (или «не сообщается
    провайдером») и ручным Model ID; смена Base URL/ключа/провайдера сбрасывает
    результат теста; ручные авторизация, заголовки, температура, лимиты, цены
    и переопределение контекста — в свёрнутом «Дополнительно»; у карточки
    подключения — «Изменить подключение» (пустое поле ключа использует
    сохранённый ключ);
  - проверки: `tests/test_simple_connection_flow.py` (25 тестов, подменённый
    транспорт), `pytest tests -q` — **1131 passed, 3 skipped**,
    `scripts/e2e_check.py` — **51/51**, браузерная проверка реальным Chrome
    (Playwright; BB Browser Automation на этом хосте недоступен: DevBrowser
    has no runtime for win32-x64) — **36/36**, консоль без ошибок, узкий экран
    380px без горизонтального переполнения; скриншоты —
    `docs/assets/screenshots/simple-connect-*.png`.
- **Подключение моделей и favicon (2026-12-23; проверенный релиз `810558c8734c24897f6b72068fc99e66b61476f2`, функциональный коммит `553f126`):**
  - `app.js`: кнопки «Проверить подключение» и «Получить модели» больше не
    заглушки `disabled: true` — вызывают `POST /api/connections/{id}/check` и
    `POST /api/connections/{id}/fetch-models` через существующий адаптер и
    `SecretStore`/`ModelRegistry`/`CostTracker`; при недоступности (демо,
    неподдерживаемый адаптер, выключенный облачный режим, нет ключа,
    отключённое подключение) показывается точная русская причина;
  - выбор провайдера из каталога (select) и кнопка «Заполнить форму
    подключения» автозаполняют известные Base URL, тип авторизации, модель,
    опубликованные цены и дополнительные заголовки провайдера (например,
    `anthropic-version`); `custom` — ручной Base URL;
  - метаданные-запросы (GET /models) идут через один изолированный
    `CostTracker` (`max_calls=1`); unknown-cost политика ослаблена ТОЛЬКО
    для этого неизбежно небиллингового метаданного запроса; лимиты вызовов
    подключения/модели сохраняются; ключ в ответы не попадает;
  - модельная генерация промпта (`generator="provider"`): выбор пары
    `(connection_id, model_id)`, неизвестная цена → 400 (блокировка),
    объявленная цена > 0 → подтверждение плана `confirm_hash` (403/409),
    ответ сохраняется как версия `source="model"`; ошибка провайдера/невалидный
    JSON → 502 без утечки ключа;
  - PRO/DEEP запуск работает по неизменяемой версии с подтверждением плана и
    бюджетами (без авто-failover и без обхода неизвестной цены);
  - favicon: `favicon.svg` (скобки `< >` + восходящая стрелка, цвета
    `#8b5cf6`→`#5b21b6` из `styles.css`), `favicon.ico` (16/32/48),
    `apple-touch-icon.png` (180×180); подключены на `/login` и в основном
    интерфейсе с версионированными URL (`?v=1`) и `Cache-Control`; иконки
    публичны без входа (`/favicon.ico`, `/favicon.svg`,
    `/apple-touch-icon.png`), остальные страницы/API закрыты;
  - серверные тексты исправлены: данные хранятся на сервере, провайдеру
    передаются только необходимые данные при выполнении запроса; убраны
    формулировки «на этом компьютере», «не покидают компьютер» и «до отдельного
    решения владельца»;
  - правило автономного деплоя GEPA закреплено в `AGENTS.md` и
    `CONTRIBUTING.md` (коммит → push → `scripts/server/deploy.sh` → проверка по
    внешнему адресу; без отдельного подтверждения обычного деплоя);
  - автономные проверки: `tests/test_model_connection_flow.py` (20 тестов:
    каталог-автозаполнение, гейт/ключ/адаптер/демо/budget, check/fetch models,
    ошибки 401/500, модельная генерация + confirm_hash + версия `model`,
    PRO по версии, публичность favicon и закрытость остального); браузерная
    проверка нового пути на локальном сервере с облачным режимом и подменённым
    HTTP-транспортом (реальной сети/трат нет): 17/17.

## Что НЕ завершено / блокеры

| Пункт | Статус | Примечание |
|---|---|---|
| HTTPS `https://gepa-studio.cc.cd` (nginx + сертификат + редирект 80→443) | ВЫПОЛНЕНО | сертификат до 23.03.2027, автопродление проверено |
| Внешний доступ к экземпляру | ОТКРЫТ, закрыт авторизацией | `/login` 200, остальное 401/302; порт 8765 снаружи закрыт |
| Автозагрузка nginx после перезагрузки сервера | ОЖИДАЕТ ОДНОЙ КОМАНДЫ ВЛАДЕЛЬЦА | после первого root-запуска nginx `disabled`; выполнить `systemctl enable nginx` (в скрипте уже исправлено) |
| Облачный режим (живые вызовы моделей) | ВКЛЮЧЁН для авторизованного owner | `--enable-live` в юните; запросы — только по явному действию в интерфейсе; ключи добавляет владелец |

---

## Проверки (фактические результаты)

- `pytest -p no:cacheprovider -q` локально (Windows, 2026-12-24, после блока
  карточек/тем/мастера): **1155 passed, 3 skipped** (3 — платформенные).
- `scripts/e2e/test_master_ux.py --strict-ui --ui-timeout 520`: **PASS 19 |
  FAIL 0 | SKIP 0** (mock OpenAI + локальный GEPA Studio + реальный Chrome;
  S1–S8: карточки, инлайн-редактор, per-model цены, каталог, темы/FOUC,
  мастер «Новый промпт», отсутствие утечек ключа/storage/pageerror).
  Независимые ревью: RB — 0 BLOCKER; R1 — 16/16 E2E + 20/20 edge-cases
  (найден и исправлен 1 BLOCKER: повторное сохранение); R2 — 30 проходов
  тем/ширин (найден и исправлен 1 BLOCKER: `null` в вопросах + контраст);
  R3 — S1,S4,S7,S8 15/15 (найден и исправлен 1 BLOCKER: «следующий подэтап»).
- `pytest tests -q` локально (Windows, 2026-12-24, после простого подключения
  модели): **1131 passed, 3 skipped** (3 пропущены — POSIX-тесты прав файлов).
- `scripts/e2e_check.py` (2026-12-24): **51/51**.
- Браузерная проверка реальным Chrome (Playwright + системный Chrome,
  подменённый транспорт провайдера на локальном сервере, 2026-12-24): **36/36**
  — состояние `/api/state` перечитывается после рестарта сервера без
  перезагрузки страницы, тест до сохранения, список моделей с контекстом и
  фильтром, сброс теста при смене URL/ключа, сохранение и авто-основная модель,
  повторное открытие карточки, смена ключа/URL, авто-подстановка основной
  модели в генерацию промпта, узкий экран 380px, консоль без ошибок.
  Скриншоты: `docs/assets/screenshots/simple-connect-01-live-off.png` …
  `simple-connect-07-narrow.png`. BB Browser Automation на этом Windows-хосте
  запустить не удалось (`DevBrowser has no runtime for win32-x64`) —
  использован реальный Chrome через Playwright.
- `pytest tests -q` локально (Windows): **1074 passed, 3 skipped** (3 пропущены —
  POSIX-тесты прав файлов).
- `pytest tests -q` на сервере (Linux, в `~/gepa-studio/venv`): **1074 passed, 3 skipped**
  (3 пропущены — Windows-only DPAPI).
- `scripts/e2e_check.py`: **51/51**.
- Браузерная проверка (Playwright + системный Chrome, реальные клики/ввод):
  **26/26 проверок** — восстановление задачи после перезапуска и продолжение
  уточнений, сохранность ответов, генерация/версии/сравнение/восстановление/
  экспорт, демо-запуск PRO, создание/запуск цепочки (4 шага), история, узкий
  экран 380px без горизонтального переполнения, без ошибок консоли.
- Живой экземпляр на сервере: healthcheck OK (`/login` 200, `/api/state` без
  cookie 401, `/` → 302 на `/login`, порт только `127.0.0.1:8765`);
  вход `owner` по паролю из `initial-password.txt` → 200 + cookie
  `Secure; HttpOnly; SameSite=Strict`; с cookie `/api/state` и `/api/tasks` → 200;
  чужой Origin → 403; чужой Host → 403; откат на предыдущий коммит и возврат — OK.
- **Финальная внешняя проверка после включения облачного режима (2026-12-23):**
  24/25 автоматических проверок + ручная сверка sha (пояснение: локальная
  рабочая копия `favicon.svg` была с CRLF; серверные байты совпали с
  git-блобом `a86ca658…`, 663 байта) — TLS/HTTPS 200, HTTP→HTTPS 301,
  `/login` 200 с иконками; `/favicon.ico` (200 `image/x-icon`),
  `/favicon.svg` (200 `image/svg+xml`), `/apple-touch-icon.png` (200
  `image/png`) без входа, `Cache-Control: public, max-age=604800`, байты
  совпадают с файлами в репозитории; `/`, `/app.js`, `/styles.css`,
  `/static/favicon.svg`, `/api/state|tasks|providers|launch/choices` без входа
  закрыты (302/401); вход `owner` → cookie `Secure; HttpOnly; SameSite=Strict`;
  `/api/state` с cookie: `demo_mode=false`, `live_calls_enabled=true`,
  `auth_required=true`; каталог провайдеров отдаёт автозаполнение (openai
  `https://api.openai.com/v1`, bearer, `gpt-4o-mini`, declared-цены;
  gigachat/yandexgpt `adapter_supported=false`); logout → 200, после выхода
  без cookie → 401; внешний порт 8765 закрыт; служба `gepa-studio.service`
  active; `nginx` active/enabled; службы Ермеса не изменились
  (`psycholog-bot` active, тот же PID 1608742; `hermes-proxy` failed, как и
  раньше; `support-bot` active). **Реальных запросов к моделям при проверке не
  выполнялось** (assistant не запускал генерацию/проверку с реальным ключом).
- Браузерная проверка нового пути (локальный сервер с `allow_live=True` и
  подменённым `httpx.MockTransport`, без сети): **17/17 PASS** — автозаполнение
  openai, создание подключения без показа ключа, «Проверить подключение»
  (успех, 2 модели), «Получить модели» + добавление `gpt-4o-mini`, назначение
  роли «Рефлексия», модельная генерация с подтверждением плана и версией
  `source=model`, PRO-запуск до терминального статуса, favicon 200 в браузере.
- `tests/test_model_connection_flow.py`: **20/20**; полный набор локально:
  **1096 passed, 3 skipped**; `e2e_check.py` — 51/51.
- **Внешняя приёмка `https://gepa-studio.cc.cd` (снаружи, 2026-12-23): 60/60
  проверок** — TLS-сертификат и цепочка (Let's Encrypt, SAN `gepa-studio.cc.cd`),
  HTTP→HTTPS 301 для `/` и `/login`, ACME-путь не проксируется; `/login` 200;
  `/` без входа → 302; 9 закрытых API без входа → 401; неверный пароль → 401;
  вход `owner` → 200 + cookie `Secure; HttpOnly; SameSite=Strict`; с cookie:
  `/api/state` (demo=false, live_calls_enabled=false, auth_required=true),
  SPA и `/app.js` 200; провайдеры: 0 TESTED; создание задачи → генерация
  промпта (версия 1) → ручная версия (2) → restore (3) → экспорт версии
  txt/md/json (без секретов); запуск QUICK по `prompt_version_id` → completed,
  calls=0, seed равен версии; PRO и запуск цепочки без моделей → 400 (честный
  отказ, живые вызовы закрыты); цепочка создана (4 шага) и проверена `ok=true`;
  история задач/запусков и экспорт запуска md/json/txt → 200; чужой Host → 403,
  чужой Origin → 403, без X-Studio-Request → 403, слишком длинный запрос → 400;
  logout → 200 и cookie очищена (Max-Age=0), после выхода без cookie → 401;
  внешний порт 8765 → connection refused.
- Сохранность после перезапуска службы GEPA (2026-12-23, 6/6): cookie осталась
  валидной, задача/3 версии/QUICK-запуск/цепочка/экспорт на месте; службы
  Ермеса и их PID не изменились.
- Симуляция логики `scripts/server/setup_https_root.sh` (без root, подменные
  команды, локаль-враждебные заглушки APT): **10 сценариев, 45/45 PASS** —
  свежая установка, идемпотентный повтор, частичная установка, сбой certbot с
  откатом файлов и повтором, ретраи ACME, неверное содержимое ACME, защита
  Ермеса (конфиг прокси / зависимость юнита), чужой прокси, отсутствие
  кандидата APT, отказ при плане обновления пакетов. Python-код с прошлого
  полного прогона не менялся (`pytest`: 1074 passed, 3 skipped).

---

## Рабочие команды

**Локально (Windows):**
```powershell
cd D:\GEPA-Prompt-Studio-RU
.venv\Scripts\python.exe -m pytest tests -q
.venv\Scripts\python.exe scripts\e2e_check.py
.venv\Scripts\python.exe -m gepa_studio.app --demo --port 8765
```

**Сервер (botdeploy):**
```bash
ssh -i ~/.ssh/psycholog-bot-deploy botdeploy@162.141.123.187
cd ~/gepa-studio/app
bash scripts/server/deploy.sh            # обновление до origin/main или deploy.sh <sha>
bash scripts/server/healthcheck.sh
bash scripts/server/backup.sh manual
bash scripts/server/rollback.sh          # откат на previous_release
systemctl --user status gepa-studio.service --no-pager
journalctl --user -u gepa-studio.service -n 50 --no-pager
```

---

## Режим приложения, адрес, служба, данные

- **Локально:** `http://127.0.0.1:8765` (только loopback), запуск
  `python -m gepa_studio.app [--demo] [--port]`; данные по умолчанию `.gepa_studio/`.
- **Сервер:** служба `gepa-studio.service` (systemd --user у `botdeploy`),
  запуск: `python -m gepa_studio.app --port 8765 --data-dir ~/gepa-studio-data
  --public-url https://gepa-studio.cc.cd --secret-store fernet`;
  адрес снаружи: `https://gepa-studio.cc.cd` (nginx 80/443 → 127.0.0.1:8765);
  внутри — только `127.0.0.1:8765`.
- **Данные:** `~/gepa-studio-data/` (0700): `studio.db` (SQLite, задачи/запуски/
  версии/цепочки), `models.json`, `connections.json`, `secrets.json` (Fernet),
  `secrets.key` (0600), `runs/`.
- **Секреты:** значения не хранятся в git и не выводятся в отчёт; в `~/gepa-studio/env`
  — хеш пароля, секрет сессий и путь к ключу Fernet (0600).

## Бэкап и откат

- Бэкап данных: `scripts/server/backup.sh [метка]` → `~/gepa-studio-backups/gepa-data-*.tar.gz`
  (0600, хранятся последние 20). `deploy.sh`/`rollback.sh` делают бэкап автоматически.
- Откат кода: `scripts/server/rollback.sh` (на `previous_release`) или
  `scripts/server/rollback.sh <sha>`; данные не затрагиваются.
- Восстановление данных из архива — см. `docs/SERVER_DEPLOY.md`.

## Известные ограничения выпуска

- Один активный запуск за раз; автоматических повторов платных шагов нет.
- Один пользователь (`owner`), без регистрации и ролей.
- Stateless cookie-сессия: logout очищает cookie в браузере, но не отзывает токен
  на сервере до истечения TTL (12 ч по умолчанию).
- Облачный режим включён для авторизованного owner; провайдеры без ключа —
  NOT CONFIGURED, статус TESTED появляется только после реального успешного
  вызова владельца. Ключи хранятся в Fernet-SecretStore на сервере и в браузер
  не возвращаются.
- Дефолт блокировки неизвестной цены и подтверждение плана сохранены:
  метаданные-запросы (проверка/список моделей) используют отдельный
  изолированный трекер; генерация и запуски без подтверждения не идут.
- `nginx` включён в автозагрузку (`enabled`) владельцем.
