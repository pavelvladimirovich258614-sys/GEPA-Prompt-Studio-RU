---
name: gepa-release
description: Безопасные тесты, коммит, push, бэкап и деплой GEPA Studio на прод gepa-studio.cc.cd с проверкой user-systemd и SHA. Использовать перед любой выкладкой, коммитом, рестартом сервиса или правкой серверных JSON.
---

# Безопасные тесты, коммит, push, бэкап и деплой GEPA Studio

## 1. Полный прогон тестов (Windows Git Bash)
```bash
cd /d/GEPA-Prompt-Studio-RU
./.venv/Scripts/python.exe -m pytest -p no:cacheprovider -q
./.venv/Scripts/python.exe scripts/e2e_check.py
./.venv/Scripts/python.exe scripts/e2e/test_master_ux.py
node --check src/gepa_studio/app/static/app.js
```
- Падающие тесты нельзя удалять или скипать без причины: сначала разобраться, потом фикс.
- Проверка запретов во фронте:
```bash
grep -rn "localStorage\|sessionStorage" src/gepa_studio/app/static/ || true
grep -rn "https\?://" src/gepa_studio/app/static/app.js src/gepa_studio/app/static/index.html || true
```

## 2. Перед коммитом
```bash
git status --short --branch
git diff --check
git diff --stat
```
- НЕ коммитить `.venv/`, `.test_tmp/`, `.bb/tmp/`, `gepa-official/`, `.gepa_studio/`, логи, дампы, `.env`, реальные ключи, локальные JSON.
- Смотреть `git diff --cached` перед коммитом; добавлять конкретные файлы задачи.
- Сообщения коммитов и документация — на русском; идентификаторы кода/API не переводить.

## 3. Сервер и SSH
```bash
ssh -i ~/.ssh/psycholog-bot-deploy botdeploy@162.141.123.187
```
- Код: `~/gepa-studio/app` (симлинки `current` НЕТ).
- Маркер релиза: `~/gepa-studio/current_release`.
- Данные: `/home/botdeploy/gepa-studio-data` (`connections.json`, `models.json`, `secrets.json`, `secrets.key`).
- Служба — ПОЛЬЗОВАТЕЛЬСКИЙ systemd: только `systemctl --user ...`. Системный `systemctl` может врать.
- Перед операциями с данными — бэкап и проверка, что файл реально создан и не пуст:
```bash
cd ~/gepa-studio/app && bash scripts/server/backup.sh
ls -la ~/gepa-studio-backups/ | tail -5
```

## 4. Кеш памяти процесса
`ModelRegistry` и `ConnectionStore` кешируются в памяти работающего Python-процесса.
НЕЛЬЗЯ править `models.json`/`connections.json` на диске под работающим старым процессом —
он перезапишет файлы своим кешем. Варианты:
- штатные аутентифицированные HTTP-запросы к `127.0.0.1:8765` с сервера;
- либо остановить/перезапустить юзер-юнит, аккуратно записать (атомарно) и сразу
  `systemctl --user restart gepa-studio.service`, затем проверить GET-запросами.

## 5. Точная последовательность деплоя
```bash
cd /d/GEPA-Prompt-Studio-RU
git push origin main
ssh -i ~/.ssh/psycholog-bot-deploy botdeploy@162.141.123.187 \
  "cd ~/gepa-studio/app && bash scripts/server/deploy.sh origin/main"
```
После деплоя проверить:
```bash
ssh -i ~/.ssh/psycholog-bot-deploy botdeploy@162.141.123.187 '
systemctl --user is-active gepa-studio.service
systemctl --user show -p MainPID -p ActiveEnterTimestamp --value gepa-studio.service | paste - -
cat ~/gepa-studio/current_release
git -C ~/gepa-studio/app rev-parse HEAD
git -C ~/gepa-studio/app rev-parse origin/main
'
curl -s -o /dev/null -w "login=%{http_code}\n" https://gepa-studio.cc.cd/login
curl -s -o /dev/null -w "state_no_auth=%{http_code}\n" https://gepa-studio.cc.cd/api/state
```
Требуется: `active`, новый MainPID/время старта (не старый PID), совпадение четырёх SHA
(локальный HEAD == origin/main == серверный HEAD == `current_release`), `/login` 200,
защищённый API без сессии 401/403 (не 500).

## 5б. Проверки после деплоя для локальных JS/CSS
- Вендоренные файлы (`src/gepa_studio/app/static/vendor/*`) не должны игнорироваться git:
  `git check-ignore -v src/gepa_studio/app/static/vendor/floating-ui.min.js` (и LICENSE) — пусто.
- На проде проверить реальные URL скриптов из `index.html` (с авторизацией → 200 `text/javascript`,
  без cookie → 302/401): например `/vendor/floating-ui.min.js`, `/help-ui.js`, `/static/...`.
  Отсутствие 404 обязательно — иначе тултипы/движок подсказок молча ломаются.

## 6. Hermes (жёсткий запрет)
`psycholog-bot`, `support-bot`, `hermes-proxy` не останавливать, не перезапускать, не чинить,
их юниты не менять. До начала работ зафиксировать их состояние (`systemctl is-active` и/или
`systemctl --user is-active`, что применимо), после — сверить: не стало хуже исходного.
Известное исходное: `psycholog-bot` и `support-bot` active, `hermes-proxy` уже был failed.
