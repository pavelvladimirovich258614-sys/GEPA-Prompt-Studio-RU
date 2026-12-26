# PROJECT_STATE.md — контрольная точка

**Закрытие сессии:** 2026-12-26 (UTC ~15:55; локально 2026-12-26 16:55 CET). Документ закрытия — этот docs-коммит поверх кодового релиза; проверка через `git rev-parse HEAD` / `git rev-parse origin/main`.
**Ветка:** `main`
**Кодовый релиз на проде:** `6ee92892c5541b3ccebf9d37464f680718e20f38` (== серверный `git rev-parse HEAD` == `cat ~/gepa-studio/current_release`); предыдущие этапы: `d97ef0b89c5a79fcf5d1e1d1a64b085e5bc79722` (двухпроходный промпт, обводки, цепочки), `27954fa3fc6f9618e2e2d80d80ad3977cc7ae8f8` (хотфикс chunked-ответов GLM), `891964664137082766676635715a58ffeab90def` (model-first).
**Текущий HEAD репозитория:** после push docs-коммит закрытия поверх `6ee9289...` (`HEAD == origin/main`); на сервере остаётся кодовый SHA `6ee9289...`. Тег контрольной точки: `checkpoint-2026-12-26-prompt-models-and-timeout`.
**Сервер:** пользовательский systemd `gepa-studio.service` (только `systemctl --user`, НЕ системный), active, PID `1722434`, старт `Sat 2026-12-26 15:45:18 CET`. Домен `https://gepa-studio.cc.cd`, вход `owner` (`/login`), код `~/gepa-studio/app` (симлинка `current` НЕТ), данные `/home/botdeploy/gepa-studio-data` (0700), бэкап перед деплоем `/home/botdeploy/gepa-studio-backups/gepa-data-20261226T144518Z-deploy-6ee92892.tar.gz` (48K).
**Живые запросы к моделям:** выполнен ОДИН контролируемый двухпроходный запуск `quality="pro"` на проде (2 вызова `zai-glm-5-3-flash`, план `max_calls=2`, подтверждение `confirm_hash`; оценка расхода в пределах ≤ $0.05 при тарифе подключения $0.15/$0.6 за 1M): HTTP 200 за 58.7 с, `passes_executed=2`, 3203 символа, `source="model"`.
**Приёмка владельцем:** хотфикс по живому фидбеку развёрнут и проверен (модели провайдера в селекторе, честные ошибки, «Повторить» без дублей задач); финальная проверка владельцем на сайте — за ним.

---

## Продолжение работы / приёмка владельца

### Что исправлено в этом релизе (хотфикс по живому фидбеку 2026-12-26)

1. **Причина сбоя «Не удалось получить промпт от модели» на проде:** HTTP-запрос прохода `quality="pro"` не укладывался в таймаут подключения 60 с → адаптер писал billable-запись с `cost_state=UNKNOWN` (usage не пришёл) → tenacity шёл на повтор → `CostTracker.check_attempt()` при `unknown_cost_policy="block"` бросал `UnknownCostError` → роут отвечал 400 с неверным советом «укажите заявленную цену в подключении». Каждая неудачная попытка занимала ровно ~63 с.
   **Исправление:** для роли `prompt_generator` HTTP-таймаут = `max(cfg.timeout_seconds, 180с)` (`factory.build_provider(timeout_override=...)`, `bindings.resolve_provider(timeout_override=...)`; у остальных ролей/цепочек/стенда прежний таймаут). Коды ошибок 400: `PROVIDER_TIMEOUT_RETRY_BLOCKED` (честный текст про таймаут/сбой и сохранённую цену `$X/$Y`, без фразы «укажите заявленную цену», `pass_number` честный или null), `UNKNOWN_MODEL_PRICE` (модель реально без цены), `BUDGET_LIMIT_EXCEEDED`. `unknown_cost_policy="block"`, `check_attempt`, `confirm_hash` и `max_calls` НЕ ослаблены (pro — 2 вызова, fast/improve — 1).
2. **В селекторе модели генератора теперь все чатовые модели провайдера:** новый `POST /api/prompt-model-choices` (query `refresh=1`; без тела или `{}`; под auth → без сессии 401). Источник — `GET /v1/models` провайдера (через существующий metadata-путь, бесплатно) + записи `ModelRegistry`; фильтр `is_chat_model_details` (флаг `completion_chat` из ответа решает в обе стороны; иначе исключаются embed/ocr/tts/transcribe/realtime/moderation/fim/whisper/speech/audio/rerank/voxtral). Серверный кэш 60 с на подключение (`ctx.prompt_chat_models_cache`), ошибка листинга кэшируется на 15 с; при сбое провайдера — 200, `stale=true`, русский `warning`, только реестровые модели (цены не выдумываются). **Ленивая регистрация:** `ModelRegistry` не растёт от простого открытия списка; выбранная модель попадает в реестр только когда реально используется (перед запуском проверяется, что `model_id` есть в чатовом списке `/v1/models`; при сохранении цены — PATCH, а при 404 → POST `/models` + PATCH) — без ослабления `bindings.validate_selection` и без правок `models_api.py`.
3. **UI «Новый промпт»:** рядом с селектором — кнопка «Обновить список» (`data-testid="refresh-prompt-models"`, обводка 1px solid) с `?`-подсказкой; выбор модели сохраняется при обновлении; в подписи опции — «· цена не задана» при неизвестной цене; клиент объединяет ответы `prompt-model-choices` и `launch/choices` по `connection_id|model_id`, кэш 30 с и дедупликация параллельных загрузок. При выборе модели без цены **сразу** показывается карточка цены в режиме «только сохранение» (`data-testid="save-prompt-model-price"`, «Сохранить цену» — генерация НЕ запускается, 0 платных вызовов, цена и модель по умолчанию в подключении не меняются); после `UNKNOWN_MODEL_PRICE` карточка переключается в режим «Сохранить цену и запустить» (`data-testid="save-price-and-run"`) и продолжает через честный план + `confirm_hash` (без скрытого `confirm_paid`). Заголовок карточки — обычный переносимый текст, `?` в конце заголовка (исправлено по BLOCKER RX2 на 380px).
4. **Ошибка генерации и «Повторить»:** при показе `prompt-error-card` жёлтая карточка плана/подтверждения удаляется из DOM, строка «Отправляем запрос к модели…» исчезает; кнопка «Повторить» (`data-testid="retry-prompt-generate"`) повторяет создание и **переиспользует уже созданную задачу** для того же текста (нет дублей в истории), не вызывает `improveNewPrompt` при неудачном создании, план подтверждается честно; при вводе текста/смене модели старая ошибка убирается. Если цена была сохранена, пока запрос был в пути, устаревший ответ `UNKNOWN_MODEL_PRICE` не открывает карточку заново, а один раз повторяет генерацию с актуальной ценой.
5. **Живые модели на проде (проверено):** 41 чатовая модель в ответе `POST /api/prompt-model-choices?refresh=1` (stale false): `deepseek-v4-1-flash-1017`, `mistral-5-flash`, `mistral-5-0-flash`, `mistral-5-nano`, `mistral-5-0-nano`, `ministral-*`, `mistral-large-4`, `zai-glm-5-3-flash` (primary, `price_state=declared`, 0.15/0.6, 4 роли), `codestral-2508` и др.; `mistral-embed`, `codestral-embed`, `mistral-ocr-*`, `voxtral-*`, `mistral-moderation-*` отфильтрованы. Новые модели `price_state=unknown` (цены не выдуманы); простой вызов списка реестр не изменил (2 → 2 модели).

### Проверки (2026-12-26, после всех исправлений)

- `./.venv/Scripts/python.exe -m pytest -p no:cacheprovider -q`: **1265 passed, 3 skipped** (+64 теста `tests/test_prompt_models_and_timeout.py`).
- `scripts/e2e_check.py`: **51/51**.
- `scripts/e2e/test_master_ux.py --strict-ui`: **PASS 19 / FAIL 0** (ожидаемый состав фикстур mock расширен до 10 моделей — смысл проверок не ослаблен).
- `scripts/e2e/test_ai_ux.py --strict-ui`: **PASS 24 / FAIL 0**.
- `scripts/e2e/test_nextgen_prompt.py --strict-ui`: **PASS 17 / FAIL 0**.
- `scripts/e2e/test_prompt_delete_ui.py`: **PASS 48 / FAIL 0** (добавлено ожидание загрузки списка моделей — устранена гонка теста; проверки не ослаблены).
- `scripts/e2e/test_prompt_models_and_timeout_ui.py --strict-ui`: **PASS 81 / FAIL 0** (новый браузерный сценарий: все чатовые модели в селекторе, фильтр нечатовых, «Обновить список» с сохранением выбора, сохранение цены без автогенерации, ошибка 500 → чистое состояние → «Повторить» без новой задачи и без improve, 4 скриншота dark/light/380, 0 pageerror, storage пуст).
- Ревьюеры: RX1 `repro.py` — exit 0 (117 проверок, `httpx.MockTransport`); RX2 `repro.py` — exit 0 (PASS 130 / FAIL 0, реальный Chrome).
- `node --check app.js` OK; `grep localStorage|sessionStorage` по `static/` — 0.
- Скриншоты: `docs/assets/screenshots/prompt-models-select-1280-dark.png`, `prompt-models-price-card-1280-light.png`, `prompt-models-error-1280-dark.png`, `prompt-models-mobile-380-dark.png` (+ обновлённые скриншоты старых E2E).

### Флот и ревью (треды оставлены открытыми)

| Роль | Тред | Итог |
|---|---|---|
| B1 Backend timeout + chat models endpoint | `thr_c2kher3szk` | `timeout_override` (factory/bindings/роут), `POST /api/prompt-model-choices`, `chat_models.py` (`is_chat_model_details`, кэш, ленивая регистрация), коды ошибок; 64 теста |
| B2 Mock fixtures + новый E2E | `thr_ptvyrfx626` | аддитивные фикстуры (3 чатовые + 2 нечатовые модели, `PROMPT_FAIL_ONCE_500`), `test_prompt_models_and_timeout_ui.py`; нашёл BUG-1 (дубль `saveModelPrice`) — исправлено координатором (`savePromptModelPrice`) |
| RX1 Ревью бюджета/таймаутов/API | `thr_efp3dbtcy7` | **0 BLOCKER** (4 NON-BLOCKER; исправлен кэш сбоя листинга на 15 с) |
| RX2 Ревью селектора и ошибок (UI) | `thr_rhdmquws96` | **1 BLOCKER** (заголовок карточки цены на 380px разваливался на 3 колонки) — исправлен (CSS `display:inline` + `?` в конец заголовка), repro 130/0; NON-BLOCKER: авто-скрытие статуса обновления (4.5 с), тексты подсказок разведены; 404 в консоли при первом сохранении цены новой модели оставлено осознанно (PATCH → 404 → POST → PATCH по контракту) |

Навыки: `bb skill list` — все 4 (`gepa-release`, `gepa-ui-check`, `gepa-connections-ux`, `gepa-prompt-ai-flow`) валидны; в `gepa-prompt-ai-flow` добавлены правила про таймаут генератора ≥180с/`PROVIDER_TIMEOUT_RETRY_BLOCKED` и про селектор чат-моделей с ленивой регистрацией.

### Живая проверка на проде (2026-12-26 ~14:49–14:51 UTC)

- `POST /api/prompt-model-choices?refresh=1` (авторизованно, с сервера): **200**, `stale=false`, `count=41`, есть `deepseek-v4-1-flash-1017`, `mistral-5-flash`, `mistral-5-0-flash`, `mistral-5-nano`, `mistral-5-0-nano`, `zai-glm-5-3-flash` (primary, declared 0.15/0.6, роли `task/reflection/evaluator/prompt_generator` — из реестра); `nonchat_leaked=[]`; реестр не вырос (2 → 2).
- Одна контролируемая генерация `quality="pro"` на `zai-glm-5-3-flash`: задача `b023d51d23a7` (сырьё: «Напиши короткий промпт для вежливого ответа клиенту, что оплата сервера не прошла и нужно проверить карту»); первый `POST /api/tasks/{id}/prompt` → **403** план `{"max_calls": 2, "passes": 2}`, цена `declared` 0.15/0.6; подтверждение `confirm_paid=true` + `confirm_hash` → **200** за **58.7 с**, `source="model"`, `quality="pro"`, **`passes_executed=2`**, `model_id="zai-glm-5-3-flash"`, версия №1, длина **3203** символа; в тексте нет thinking и анкеты. Повторных платных вызовов не было (стоимость ≤ $0.05 по тарифу 0.15/0.6).
- `GET /api/chains` → 200, цепочка владельца `094393e62cab` «Цепочка: записать людей на вебинар» на месте (`GET /api/chains/094393e62cab` → 200, 4 шага).
- Подключение `7c8bba819a52` единственное: `default_model`/primary `zai-glm-5-3-flash`, `price_input_per_1m=0.15`, `price_output_per_1m=0.6`, `timeout_seconds=60.0` (настройка подключения не менялась — override 180с действует только в роуте генератора промпта); модели подключения: `codestral-2508` (без primary/цены) и `zai-glm-5-3-flash` (primary, цена резолвится из тарифа default_model).
- Внешне: `https://gepa-studio.cc.cd/login` → 200; `/api/state`, `/api/models` без входа → 401; `POST /api/prompt-model-choices` без входа → **401** (не 200/500). Статика с сессией: `/app.js` 200 (316 694 B), `/styles.css` 200 (89 475 B).
- `journalctl --user -u gepa-studio.service --since "2026-12-26 15:45:18" --no-pager -p err` → пусто; grep error/traceback/500 — пусто.
- Hermes не изменён: `psycholog-bot` system active, `support-bot` user active, `hermes-proxy` system failed (предсуществующее состояние).
- Probe-задача `b023d51d23a7` осталась в истории (штатного DELETE задачи в API нет); старые задачи/версии/цепочка владельца не тронуты. Временный скрипт проверки с сервера удалён.

### Следующий шаг владельца и бэклог

1. Проверка владельцем на `https://gepa-studio.cc.cd` (Ctrl+F5):
   - «Новый промпт» → список «Модель, которая пишет промпт»: видны `deepseek-v4-1-flash-1017`, `mistral-5-flash`, `mistral-5-0-flash`, `mistral-5-nano`, `mistral-5-0-nano`, другие чатовые модели; кнопка «Обновить список» работает (выбор не сбрасывается).
   - Выбрать `mistral-5-flash`/DeepSeek → сразу карточка цены: ввести цену за 1 млн вход/выход → «Сохранить цену» → генерация сама НЕ стартует; цена сохранится за этой моделью, цена и модель по умолчанию в подключении не изменятся. Пока цену вводить не хочется — оставить primary `zai-glm-5-3-flash`.
   - На `zai-glm-5-3-flash` нажать «Создать промпт» → подтвердить план → промпт создаётся без ошибки «неизвестной стоимости»; при ошибке жёлтая карточка не висит рядом, «Повторить» не плодит копии задач.
2. Повторные платные вызовы — только по явному действию владельца; `unknown_cost_policy="block"`, `confirm_hash`, `max_calls` не ослаблять; Hermes и чужие службы не трогать.
3. Бэклог (НЕ делать без поручения): SPLIT/WDA для перегруженных шагов цепочек; переменные шаблонов и тест-наборы (MIPRO/DSPy-подход); PromptBreeder/PromptAgent (нужен датасет); ProPO/Error Taxonomy для «Проверки промпта»; проверка DEEP на тестовых примерах по желанию владельца.
4. Не возвращать: чипсы «Примеры» и длинные простыни на «Новом промпте», дефолты `rule`/`template` вместо `provider`, анкету в основном потоке, баг `safeDomId`, тихий откат модели в шаблон, «сохранить цену» без PATCH и тихий успех, «Повторить» с новой задачей, таймаут 60с для `prompt_generator`.

### Стартовый промпт для следующего треда BB (скопировать целиком)

```text
Продолжи GEPA-Prompt-Studio-RU в D:\GEPA-Prompt-Studio-RU. Сначала прочитай AGENTS.md, .bb/AGENTS.md и docs/PROJECT_STATE.md; применяй проектные навыки gepa-release, gepa-ui-check, gepa-connections-ux, gepa-prompt-ai-flow (.bb/skills/).

Актуальное состояние: прод https://gepa-studio.cc.cd развёрнут на кодовом коммите 6ee92892c5541b3ccebf9d37464f680718e20f38; docs-коммит закрытия — проверить git rev-parse HEAD == origin/main; тег checkpoint-2026-12-26-prompt-models-and-timeout проверить git ls-remote --tags origin. Служба пользовательская: только systemctl --user gepa-studio.service (не системный), код ~/gepa-studio/app (симлинки current НЕТ), маркер ~/gepa-studio/current_release, данные /home/botdeploy/gepa-studio-data. На проде одна карточка Mistral 7c8bba819a52 с primary zai-glm-5-3-flash (ctx 1048576, ключ в SecretStore), цена подключения 0.15/0.6 за 1M, codestral-2508 без primary/ролей.

Уже работает: генератор промпта с HTTP-таймаутом max(cfg.timeout_seconds, 180с) для роли prompt_generator; честные коды ошибок 400 (PROVIDER_TIMEOUT_RETRY_BLOCKED при UnknownCostError с заявленной ценой — про таймаут и сохранённую цену, UNKNOWN_MODEL_PRICE при реально неизвестной цене, BUDGET_LIMIT_EXCEEDED); POST /api/prompt-model-choices (query refresh=1) отдаёт все чатовые модели провайдера из /v1/models + реестр с фильтром (completion_chat, без embed/ocr/voxtral/moderation/fim), кэш 60с (сбой 15с), stale=true + warning при недоступности провайдера, ленивая регистрация выбранной модели в ModelRegistry только при реальном использовании; селектор «Модель, которая пишет промпт» с кнопкой «Обновить список» (data-testid=refresh-prompt-models) и ?-подсказкой; при выборе модели без цены сразу карточка цены save-prompt-model-price («Сохранить цену» — без запуска генерации); после UNKNOWN_MODEL_PRICE кнопка save-price-and-run продолжает через честный план + confirm_hash (без скрытого confirm_paid); ошибка генерации убирает жёлтый план и строку «Отправляем запрос к модели…», «Повторить» (data-testid=retry-prompt-generate) переиспользует task_id того же текста и не вызывает improve; quality="pro" (2 прохода), ACE-«Улучшить», версии справа, цепочки, удаление версий, «Очистить поле» — сохранены.

Правила: Hermes (psycholog-bot, support-bot, hermes-proxy) НЕ трогать; ключи/пароли не печатать; никакого localStorage/sessionStorage, CDN и внешних загрузок; unknown_cost_policy="block", confirm_hash и max_calls не ослаблять; цены не выдумывать; не возвращать чипсы «Примеры», анкету и дефолты rule/template; не ломать safeDomId-фикс и chunked-нормализацию _extract_message_text; не делать rm -rf, git reset --hard и интерактивные команды; коммиты/пуш/деплой/правка прод-данных — только координатор; реальные платные вызовы — только по явному действию владельца.

Первый шаг: дождаться финальной проверки владельца на сайте и правок по его фидбеку; не переписывать уже принятые решения и не создавать дубли подключений.
```

---

## Что завершено (изменения этого блока)

- **Хотфикс моделей и таймаута генератора (2026-12-26; кодовый релиз `6ee92892c5541b3ccebf9d37464f680718e20f38`, docs-закрытие — вершина `main`):**
  - таймаут `prompt_generator` = `max(cfg.timeout_seconds, 180с)` (`factory.build_provider(timeout_override=...)`, `bindings.resolve_provider(timeout_override=...)`; остальные роли/цепочки/стенд без изменений); коды ошибок 400: `PROVIDER_TIMEOUT_RETRY_BLOCKED` / `UNKNOWN_MODEL_PRICE` / `BUDGET_LIMIT_EXCEEDED`; `unknown_cost_policy="block"`, `check_attempt`, `confirm_hash`, `max_calls` не ослаблены;
  - `POST /api/prompt-model-choices` (query `refresh=1`) + `app/chat_models.py`: чатовые модели из `/v1/models` + реестр, фильтр `is_chat_model_details` (флаг `completion_chat`, fallback-исключения embed/ocr/tts/transcribe/realtime/moderation/fim/whisper/speech/audio/rerank/voxtral), кэш 60с (сбой 15с), `stale=true`+`warning` при недоступности, без мутации `ModelRegistry`; ленивая регистрация выбранной модели перед запуском промпта/при сохранении цены (PATCH → 404 → POST `/models` → PATCH);
  - UI: кнопка «Обновить список» (`refresh-prompt-models`) с `?`-подсказкой и сохранением выбора; объединение `prompt-model-choices` + `launch/choices` на клиенте (кэш 30с, дедупликация параллельных загрузок); карточка цены в двух режимах (`save-prompt-model-price` без автогенерации / `save-price-and-run` после `UNKNOWN_MODEL_PRICE`), заголовок переносимый (BLOCKER RX2 на 380px закрыт); ошибка генерации чистит жёлтый план и строку «Отправляем запрос к модели…»; «Повторить» (`retry-prompt-generate`) переиспользует `task_id` того же текста и не вызывает improve;
  - проверки: `pytest` — 1265 passed / 3 skipped; `e2e_check` 51/51; `test_master_ux` 19/0; `test_ai_ux` 24/0; `test_nextgen_prompt` 17/0; `test_prompt_delete_ui` 48/0; `test_prompt_models_and_timeout_ui` 81/0; ревью RX1 — 0 BLOCKER, RX2 — 1 BLOCKER (исправлен, repro 130/0); живая проверка прода: 41 чатовая модель, `quality="pro"` 200 за 58.7с, `passes_executed=2`, 3203 символа.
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

- `pytest -p no:cacheprovider -q` локально (Windows, 2026-12-26, после хотфикса моделей/таймаута):
  **1265 passed, 3 skipped**; `scripts/e2e_check.py` — 51/51; `test_master_ux --strict-ui` —
  19/0; `test_ai_ux --strict-ui` — 24/0; `test_nextgen_prompt --strict-ui` — 17/0;
  `test_prompt_delete_ui` — 48/0; `test_prompt_models_and_timeout_ui --strict-ui` — 81/0;
  RX1 `repro.py` — exit 0 (117 проверок); RX2 `repro.py` — exit 0 (PASS 130 / FAIL 0).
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
