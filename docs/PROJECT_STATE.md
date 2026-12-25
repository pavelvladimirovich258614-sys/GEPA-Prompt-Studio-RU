# PROJECT_STATE.md — контрольная точка

**Закрытие сессии:** 2026-12-25 (UTC ~14:37; локально 2026-12-25 15:37 CET). Документ закрытия — этот docs-коммит; runtime-код на проде уже развёрнут, повторный деплой не требовался.
**Ветка:** `main`
**Кодовый релиз на проде (хотфикс chunked-ответов):** `27954fa3fc6f9618e2e2d80d80ad3977cc7ae8f8` (== серверный `git rev-parse HEAD` == `cat ~/gepa-studio/current_release`); предыдущие этапы: `891964664137082766676635715a58ffeab90def` (model-first промпт/темы/подсказки), `2df0722b95d7c6a5f68c0a8557da1a08be5dd411` (docs-точка прошлой сессии).
**Текущий HEAD репозитория:** проверять `git rev-parse HEAD` — после push это docs-коммит закрытия поверх `27954fa3...` (`git rev-parse HEAD == git rev-parse origin/main`). Тег контрольной точки: `checkpoint-2026-12-25-mistral-chunked-content-fix`.
**Сервер:** пользовательский systemd `gepa-studio.service` (только `systemctl --user`, НЕ системный `systemctl`), active, PID на 2026-12-25 15:32 UTC = `1707223`, старт `Fri 2026-12-25 15:32:57 CET`. Домен `https://gepa-studio.cc.cd`, вход `owner` (`/login`), код `~/gepa-studio/app` (симлинка `current` НЕТ), данные `/home/botdeploy/gepa-studio-data` (0700).
**Живые запросы к моделям:** выполнен ОДИН согласованный живой вызов владельца для приёмки (см. ниже, ~$0.001–0.005 при цене подключения $0.15/$0.6 за 1M); остальные проверки — локальный mock, 0 платных вызовов.
**Приёмка владельцем:** технические проверки, E2E и ревью пройдены; живая генерация на проде работает; финальная визуальная приёмка на сайте — за владельцем.

---

## Продолжение работы / приёмка владельца

### Хотфикс 2026-12-25: chunked `message.content` Mistral GLM (живая ошибка 502)

**Причина (доказана на живом ответе Mistral):** для `zai-glm-5-3-flash` провайдер вернул HTTP 200, `finish_reason="stop"`, `usage.completion_tokens=957` (включая `reasoning_tokens=726`), но `message.content` — **список** чанков:
`[{"type":"thinking","thinking":[{"type":"text","text":"...рассуждение..."}]}, {"type":"text","text":"{\"prompt_text\":\"...\"}"}]`.
Адаптер `OpenAICompatibleProvider._record_success` возвращал `message.content` как есть (list), `PromptGenerator` ожидал строку и честно падал «Модель вернула пустой ответ вместо промпта» → HTTP 502. Без нормализации в адаптере этот отказ ломал бы также GEPA, цепочки и оценку моделей, поскольку GLM назначена на 4 текстовые роли.

**Исправлено:**
- `src/gepa_studio/providers/openai_compatible.py`: добавлен `_extract_message_text(message) -> str`; строковый `content` и `None` обрабатываются как раньше; `list/tuple` чанков склеиваются (`"".join`) **только** из `type == "text"` (или чанков без типа с строковым `text`), чанки `thinking`, `reasoning`, `reasoning_content`, `thought` **никогда не включаются** в возвращаемый текст, логи или ошибки; пустой результат (только thinking) возвращает `""` (семантика аудита сохранена); `_record_success` (общий для `chat` и `achat`) теперь возвращает `str`.
- `src/gepa_studio/prompt_gen/generator.py`: `_parse_provider_answer` сначала пробует `json.loads(_strip_code_fences(answer))`; только при неудаче извлекает подстроку от первого `{` до последнего `}` и парсит её; проверка `dict` + непустого строкового `prompt_text` не ослаблена.
- `scripts/e2e/mock_openai.py`: для `zai-glm-5-3-flash` seed-генерация теперь отдаёт chunked-ответ (thinking + text) с маркером `MOCK_LLM_THINKING_SHOULD_NOT_LEAK`, чтобы регрессия ловилась локально; `test_ai_ux.py` получил SMOKE-13 и проверки отсутствия утечки thinking в S2/S4, `test_master_ux.py` — нормализацию content в smoke.
- **Честный вывод:** предыдущий mock E2E проверял только строковый `message.content`, поэтому баг всплыл только на живом провайдере. Теперь mock воспроизводит chunked-формат Mistral GLM, и живой smoke-вызов после изменения парсера ответа остаётся обязательным по навыку `gepa-prompt-ai-flow`.
- Тесты: `tests/test_chunked_content_response.py` (11 тестов: синхронный/асинхронный provider.chat, thinking-only → `""` с записью usage, реальный объект OpenAI SDK `ChatCompletion` + клиент SDK, чанки-объекты, строки/None, варианты JSON-обёрток и отказ на мусор/пустой prompt_text, полный HTTP-flow приложения с chunked-моком).

### Реализованный model-first поток и интерфейс (этап 8919646, сохранён)

- `PromptBody.generator="provider"` по умолчанию, гейт `state.ready`/`allow_not_ready` только для явного офлайн-шаблона; автовыбор модели при пустом `selection` (роль `prompt_generator_model` → primary → `NO_MODEL_SELECTED`); мета-промпт модели пишет готовый промпт из короткого сырья без вопросов пользователю; ответы аддитивно содержат `model_id`, `connection_id`, `source`/`version_source`.
- UI «Новый промпт»: `.prompt-workspace` две колонки (≥1100px)/стек (380), placeholder-пример с пустым `value`, видимые чипсы примеров, видимый селектор «Модель, которая пишет промпт» (`data-testid="prompt-model-select"`), одна кнопка «Создать промпт», скрытые в «Дополнительно» `generator-kind`/`analysis-kind`/`allow-not-ready`, офлайн-шаблон только как явная опция «Без ИИ: простой шаблон офлайн» с янтарным бейджем; ошибки модели без тихого отката в шаблон («Повторить»/«Выбрать другую модель», кнопка снова enabled).
- Неизвестная цена: JSON 400 `code="UNKNOWN_MODEL_PRICE"` + `model_id`/`connection_id` + совместимый `detail`; на фронте `.price-required-card` с полями входа/выхода, ссылкой на прайс, честной оценкой стоимости и кнопкой «Сохранить цену и запустить» (per-model PATCH → повтор → при 403 `planned` подтверждение с `confirm_paid`/`confirm_hash`); `unknown_cost_policy="block"` и `confirm_hash` не ослаблены.
- «Улучшить» идёт через модель (`improve: true`, `base_prompt_text`), создаёт новую версию `source="model"`, старые не затираются; список версий с источником, блок предположений, построчный diff; активная модель видна в шапке (`active-model-badge`/`.model-indicator`) на всех вкладках.
- Темы «Как в системе / Дневная / Ночная» (`theme.js`, cookie + `/api/ui/preferences`, без localStorage, anti-FOUC), локальный Floating UI 1.8.1 MIT в `static/vendor/`, `help-ui.js`: во всех разделах 21 уникальная `.help-tip` и 16 `.section-guide` (hover/focus/tap/Escape, портал в body).
- Навыки: `.bb/skills/gepa-prompt-ai-flow/SKILL.md` (добавлен урок chunked content/Mistral GLM и обязательный живой smoke), `.bb/AGENTS.md`, `gepa-release` (проверка `git check-ignore` вендоренных файлов и HTTP 200 новых JS на проде).

### Проверки (2026-12-25, после хотфикса)

- `./.venv/Scripts/python.exe -m pytest -p no:cacheprovider -q`: **1180 passed, 3 skipped** (было 1169; +11 новых тестов chunked-ответов).
- `scripts/e2e_check.py`: **51/51**.
- `scripts/e2e/test_master_ux.py --strict-ui --ui-timeout 520`: **PASS 19 / FAIL 0 / SKIP 0**.
- `scripts/e2e/test_ai_ux.py --strict-ui`: **PASS 24 / FAIL 0 / SKIP 0** (включая SMOKE-13 chunked content zai-glm-5-3-flash и проверки отсутствия thinking в S2/S4).
- `node --check` app.js/theme.js/help-ui.js/vendor Floating UI — OK; grep `localStorage|sessionStorage` по static — 0; внешних запросов в E2E — 0; ключ в DOM — нет; pageerror — 0.
- Ревью предыдущего этапа: RA (`thr_dbk5agxvyw`) 0 BLOCKER, RC (`thr_d9ndjby9ja`) 0 BLOCKER + независимый 17/17, RB (`thr_2mxmbwtyym`) тред завис после 19 скриншотов — остановлен, визуальный обзор выполнен координатором (0 BLOCKER). Для этого хотфикса дополнительный ревьюер не требовался (точечная правка, покрыта 11 новыми тестами).

### Живая генерация на проде (2026-12-25 ~14:33 UTC / 15:33 CET, один контролируемый вызов)

Выполнен через `~/gepa-studio/venv/bin/python` по HTTP к работающему `127.0.0.1:8765` (пароль владельца читался из `~/gepa-studio/initial-password.txt`, в вывод не печатался):
- `POST /api/auth/login` → **200**; `POST /api/tasks` → **200** (task `fb1cc7c7b953`); `POST /api/tasks/{id}/prompt` с `selection={"connection_id":"7c8bba819a52","model_id":"zai-glm-5-3-flash"}` → **403** с планом (цена подключения `0.15/0.6` за 1M, `price_state=declared`); повтор с `confirm_paid=True` + `confirm_hash` → **200**.
- `prompt_text` длина **2489** символов, непустой связный русский промпт про вежливого помощника кофейни; начало: «Ты — вежливый цифровой помощник кофейни «[НАЗВАНИЕ КОФЕЙНИ]» (далее — Бот)…»; `model_id="zai-glm-5-3-flash"`, `connection_id="7c8bba819a52"`, `source="model"`, `version_source="model"`, `version_number=1`, версия `4dd3a3aba5eb4bf194e765b15b39231a`; thinking-маркер в тексте отсутствует (`thinking_leak_check=False`); в `/api/tasks/{id}/versions` версия сохранена с `source="model"`.
- Статус `availability` модели в `/api/models` остался `unknown` — код не переводит модель в TESTED автоматически по факту генерации (менять логику статусов не стали; зафиксирован факт).
- Стоимость: 1 платный вызов по цене подключения `$0.15/$0.6` за 1M токенов; ожидаемо ~$0.001–0.005, лимит задачи $0.05 не превышен.

### Прод-данные и сервер (проверено 2026-12-25 14:32–14:37 UTC / 15:32–15:37 CET)

- `HEAD == origin/main == current_release == 27954fa3fc6f9618e2e2d80d80ad3977cc7ae8f8`; служба active, PID `1707223`, старт `Fri 2026-12-25 15:32:57 CET`.
- Подключение `7c8bba819a52` (Mistral, ключ в SecretStore — `secrets.json` содержит только id `7c8bba819a52`) на месте; `default_model`/primary = `zai-glm-5-3-flash` (ctx 1048576, 4 текстовые роли), `codestral-2508` без primary/ролей; цена подключения `0.15/0.6` (владелец указал), цена модели в `/api/models` `None`, резолвится тариф подключения для default-модели по правилу `resolve_model_tariff`.
- Бэкапы: `/home/botdeploy/gepa-studio-backups/gepa-data-20261225T143257Z-deploy-27954fa3.tar.gz` (перед хотфикс-деплоем), ранее `gepa-data-20261225T132429Z-deploy-89196466.tar.gz`, `gepa-data-20261224T161443Z-pre-cleanup.tar.gz`. Ничего не удалялось.
- HTTP: `https://gepa-studio.cc.cd/login` → 200, `/api/state` без входа → 401, `/api/models` без входа → 401; `/vendor/floating-ui.min.js` и `/help-ui.js` с авторизацией → 200, без cookie → 302 на `/login`.
- Финальная проверка после docs-коммита (14:37 UTC): `gepa-studio.service` active, PID 1707223, `HEAD==current_release==27954fa3...`; `/login`→200, `/api/state` и `/api/models` без входа→401; `/api/health` без входа→401 (авторизация требуется).
- Hermes не изменён: `psycholog-bot` system active, `support-bot` user active, `hermes-proxy` system failed (предсуществующее состояние).

### Открытые вопросы / Следующий шаг — приёмка владельца

1. Финальная визуальная приёмка владельцем Павлом на `https://gepa-studio.cc.cd` (Ctrl+F5): «Новый промпт» → сырьё → «Создать промпт» → при плане «Подтвердить и создать» → живой промпт от `zai-glm-5-3-flash` справа на том же экране без анкеты; наведение/тап на `?` и раскрытие «Как этим пользоваться — инструкция».
2. Живая модельная генерация уже подтверждена одним вызовом (2489 символов, версия `source="model"`); повторные живые вызовы — только по явному действию владельца с контролем бюджета.
3. Открытые идеи из исследования (НЕ делать без поручения): режим самокритики PromptWizard как переключатель; Arena/сравнение нескольких моделей; переменные шаблона и тест-наборы (`promptfoo`, `DSPy` сигнатуры). Код `linshenkx/prompt-optimizer` (AGPL-3.0) НЕ копировался.

### Архив прошлых этапов (не текущий путь)

`8919646` (model-first промпт без анкеты, видимая модель, инлайн-цена, темы, подсказки/инструкции), `2df0722` (docs-точка), `8919646`/`27b9e41` (карточки подключений inline, PATCH цен/ролей), `46e3a56` (docs), `d8e7385`/`4094485` (простое подключение по Base URL+ключу), `810558c` (облачный режим/HTTPS). Старые описания ниже — историческая летопись.

### Стартовый промпт для следующего треда BB (скопировать целиком)

```text
Продолжи GEPA-Prompt-Studio-RU в D:\GEPA-Prompt-Studio-RU. Сначала прочитай обновлённые AGENTS.md, .bb/AGENTS.md и docs/PROJECT_STATE.md; применяй проектные навыки gepa-release, gepa-ui-check, gepa-connections-ux, gepa-prompt-ai-flow (лежат в .bb/skills/ и доступны как slash-команды).

Актуальное состояние: прод https://gepa-studio.cc.cd развёрнут на code SHA 27954fa3fc6f9618e2e2d80d80ad3977cc7ae8f8 (docs-коммит закрытия — проверить git rev-parse HEAD; последний docs-тег контрольной точки: checkpoint-2026-12-25-mistral-chunked-content-fix — проверить git ls-remote --tags origin). Служба пользовательская: только systemctl --user gepa-studio.service (не системный systemctl), каталог кода ~/gepa-studio/app (симлинка current НЕТ), маркер ~/gepa-studio/current_release, данные /home/botdeploy/gepa-studio-data. На проде одна карточка Mistral 7c8bba819a52 с primary zai-glm-5-3-flash (ctx 1048576, ключ в SecretStore), цена подключения 0.15/0.6 за 1M (владелец указал), codestral-2508 без primary/ролей.

УЖЕ РАБОТАЕТ model-first поток без анкеты: сырой текст → модель → готовый промпт одним кликом; гейт state.ready только для явного офлайн-шаблона; дефолт PromptBody.generator="provider" (не откатывать к старым дефолтам rule/template!). Исправлен chunked message.content Mistral GLM (thinking+text) в адаптере; mock E2E воспроизводит chunked-ответ. Живая генерация на проде проверена (zai-glm-5-3-flash, 200, версия source=model). Есть видимый селектор модели, бейдж активной модели в шапке, карточка цены «Сохранить цену и запустить», «Улучшить» через модель с версиями/diff, темы, локальный Floating UI в static/vendor (MIT), подсказки «?» и section-guide во всех разделах.

Ждём финальной визуальной приёмки владельца Павла и его фидбека; не переделывать уже принятые решения и не создавать дубли подключений. Правила безопасности: Hermes (psycholog-bot, support-bot, hermes-proxy) НЕ трогать; ключи/пароли не печатать; никакого localStorage/sessionStorage, CDN и внешних загрузок; unknown_cost_policy="block" и confirm_hash не ослаблять; цены не выдумывать; не выполнять rm -rf, git reset --hard и деструктивные/интерактивные команды; коммиты/пуш/деплой/правку прод-данных делает только координатор.

Первый шаг: дождаться финальной визуальной приёмки владельца; при необходимости — точечные правки по его фидбеку, не переписывая уже сделанное.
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
