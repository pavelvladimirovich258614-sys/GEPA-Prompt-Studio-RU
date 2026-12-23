# PROJECT_STATE.md — контрольная точка

**Обновлено:** 2026-12-23 (внешний HTTPS `https://gepa-studio.cc.cd` открыт, внешняя приёмка пройдена)
**Ветка:** `main`
**Опубликованный HEAD и развёрнутый SHA:** совпадают; фактические значения —
`git log --oneline -1 origin/main` и `~/gepa-studio/current_release` на сервере
(сверка выполняется после каждого деплоя)

---

## Продолжение работы (следующая сессия)

1. **HTTPS открыт** (`https://gepa-studio.cc.cd`, сертификат Let's Encrypt до
   23.03.2027, автопродление `certbot.timer` проверено). Остался один хвост
   первого root-запуска: `nginx` установлен и активен, но в автозагрузке
   остался `disabled` (в скрипте исправлено — `systemctl enable nginx`).
   Владельцу достаточно один раз выполнить в административной консоли
   (ничего не перезапускает):
   `systemctl enable nginx`
2. Вход владельца: `https://gepa-studio.cc.cd/login`, пользователь `owner`,
   пароль — в `~/gepa-studio/initial-password.txt` на сервере (0600; в чат и
   отчёты не выводится). Сменить пароль после входа (`docs/SERVER_DEPLOY.md`).
3. Живые вызовы моделей выключены (`--enable-live` не передаётся). Для включения
   нужно отдельное решение владельца: провайдер, модель, денежный лимит;
   после него — первый реальный тест и перевод статуса провайдера в TESTED.
4. Дополнительно (не блокирует выпуск): серверное время жизни cookie-сессии —
   12 часов без отзыва на сервере (stateless HMAC-токен; logout очищает cookie,
   но старый токен валиден до истечения); таймер автобэкапа данных не настроен
   (бэкап — `scripts/server/backup.sh`, вызывается перед каждым деплоем/откатом).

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

## Что НЕ завершено / блокеры

| Пункт | Статус | Примечание |
|---|---|---|
| HTTPS `https://gepa-studio.cc.cd` (nginx + сертификат + редирект 80→443) | ВЫПОЛНЕНО | сертификат до 23.03.2027, автопродление проверено |
| Внешний доступ к экземпляру | ОТКРЫТ, закрыт авторизацией | `/login` 200, остальное 401/302; порт 8765 снаружи закрыт |
| Автозагрузка nginx после перезагрузки сервера | ОЖИДАЕТ ОДНОЙ КОМАНДЫ ВЛАДЕЛЬЦА | после первого root-запуска nginx `disabled`; выполнить `systemctl enable nginx` (в скрипте уже исправлено) |
| Живые вызовы моделей | ВЫКЛЮЧЕНЫ | требуют отдельного решения владельца (провайдер/модель/бюджет) |

---

## Проверки (фактические результаты)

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
  чужой Origin → 403; чужой Host → 403; провайдеры: 0 TESTED; задача сохранилась
  после перезапуска службы; откат на предыдущий коммит и возврат — OK.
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
- Живые вызовы моделей выключены; ни один провайдер не TESTED.
- `nginx` после первого root-запуска остался `disabled` в автозагрузке:
  до выполнения `systemctl enable nginx` после перезагрузки сервера сайт не
  поднимется автоматически (скрипт это уже исправляет при повторном запуске).
