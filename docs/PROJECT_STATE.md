# PROJECT_STATE.md — контрольная точка

**Обновлено:** 2026-12-23 (после блока «рабочий цикл, часть 3» и закрытого серверного деплоя)
**Ветка:** `main`
**Опубликованный HEAD:** `666350c30fb40f0f78ece9010b74d7aa58bfc61f` (после этого — только правка
документации; фактический SHA см. `git log --oneline -1 origin/main`)
**Развёрнутый на сервере SHA:** совпадает с опубликованным (проверяется файлом
`~/gepa-studio/current_release` на сервере)

---

## Продолжение работы (следующая сессия)

1. **Блокер: внешний HTTPS (`gepa-studio.cc.cd`).** На сервере нет nginx/certbot,
   у `botdeploy` нет root. Подготовлен идемпотентный root-скрипт
   `scripts/server/setup_https_root.sh` (доработан: жёсткое исключение служб
   Ермеса — read-only проверки до установки, установка только новых пакетов
   `--no-upgrade`, deploy-hook и `certbot renew --dry-run` ограничены только
   сертификатом `gepa-studio.cc.cd`, откат — только файлов конфигурации).
   Владельцу нужно один раз запустить его из административной консоли
   хостинга (команда — в `docs/SERVER_DEPLOY.md`, раздел «Reverse proxy и
   HTTPS»). После запуска — внешняя приёмка и обновление этой точки.
   Приложение к шагу готово (`--public-url https://gepa-studio.cc.cd`,
   Host/Origin защиты включены, cookie Secure при `X-Forwarded-Proto: https`).
2. Первый вход владельца: пользователь `owner`, пароль — в
   `~/gepa-studio/initial-password.txt` на сервере (0600). Сменить пароль после
   входа (команды — в `docs/SERVER_DEPLOY.md`).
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

## Что НЕ завершено / блокеры

| Пункт | Статус | Блокер |
|---|---|---|
| HTTPS `https://gepa-studio.cc.cd` (nginx + сертификат + редирект 80→443) | НЕ ВЫПОЛНЕНО | нет root на сервере (у `botdeploy` только 2 systemctl-restart в sudoers); нужен одноразовый root-шаг владельца |
| Внешний доступ к экземпляру | НЕ ОТКРЫТ | следствие предыдущего пункта; приложение слушает только 127.0.0.1:8765 |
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
  адрес снаружи после root-шага: `https://gepa-studio.cc.cd`;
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
- Внешний HTTPS не включён (нужен root-шаг владельца).
