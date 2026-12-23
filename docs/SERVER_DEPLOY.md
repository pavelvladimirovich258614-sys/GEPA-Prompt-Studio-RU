# SERVER_DEPLOY.md — закрытый экземпляр на сервере

**Сервер:** `botdeploy@162.141.123.187` (Ubuntu 24.04, ключ `~/.ssh/psycholog-bot-deploy`)
**Домен:** `gepa-studio.cc.cd` (A → `162.141.123.187`, AAAA нет)
**Публичный адрес:** `https://gepa-studio.cc.cd`
**Внутренний порт:** `127.0.0.1:8765` (наружу не публикуется)

> ВАЖНО про права: у пользователя `botdeploy` НЕТ sudo (только перезапуск
> `psycholog-bot` и `hermes-proxy`). Поэтому установка пакетов, nginx и
> сертификат HTTPS — отдельный одноразовый шаг владельца/администратора
> сервера с root (см. «Reverse proxy и HTTPS»). Всё остальное (код, venv,
> служба systemd --user, данные, бэкап, откат) разворачивает `botdeploy`.

---

## Что где лежит на сервере

| Путь | Назначение | Права |
|---|---|---|
| `~/gepa-studio/app` | git-репозиторий (закреплённый коммит) | 0755 |
| `~/gepa-studio/venv` | venv (`python3 -m venv --system-site-packages`) | 0755 |
| `~/gepa-studio/env` | `GEPA_STUDIO_AUTH_USER`, `..._PASSWORD_HASH`, `..._SESSION_SECRET`, `..._SECRET_KEY_FILE` | 0600 |
| `~/gepa-studio/initial-password.txt` | первичный пароль владельца (только при первом деплое) | 0600 |
| `~/gepa-studio/current_release` | SHA развёрнутого коммита | 0600 |
| `~/gepa-studio/previous_release` | SHA предыдущего релиза (для отката) | 0600 |
| `~/gepa-studio-data/` | `studio.db`, `models.json`, соединения, `secrets.json` (Fernet), `secrets.key`, `runs/` | 0700 |
| `~/gepa-studio-backups/` | архивы данных `gepa-data-*.tar.gz` (хранятся последние 20) | 0700 |
| `~/.config/systemd/user/gepa-studio.service` | юнит службы (Linger=yes у botdeploy включён) | 0644 |

Данные лежат ВНЕ каталога релиза: смена/откат кода их не трогает.
Секреты: `secrets.json` зашифрован Fernet (`cryptography==41.0.7`), ключ —
`~/gepa-studio-data/secrets.key` (0600). Plaintext-fallback отсутствует.
Windows DPAPI на Linux не используется.

---

## Развёртывание (выполняет botdeploy)

```bash
# первично:
git clone https://github.com/pavelvladimirovich258614-sys/GEPA-Prompt-Studio-RU.git ~/gepa-studio/app
cd ~/gepa-studio/app
bash scripts/server/deploy.sh            # деплоит origin/main

# или конкретный проверенный коммит:
bash scripts/server/deploy.sh <sha>
```

`deploy.sh` (идемпотентно): fetch/checkout → venv + `pip install -e .` →
права каталогов → создание `env`/`initial-password.txt` (только если их
нет) → бэкап данных → установка юнита и `systemctl --user restart` →
`healthcheck.sh` → фиксация `previous_release`/`current_release`.

Служба запускается командой:

```
python -m gepa_studio.app --port 8765 --data-dir ~/gepa-studio-data \
  --public-url https://gepa-studio.cc.cd --secret-store fernet
```

Юнит запускает приложение с `--enable-live` (облачный режим для
авторизованного `owner`): вход обязателен (публичный URL без авторизации не
стартует), ключи хранятся только в Fernet-SecretStore, а сетевые запросы к
провайдерам выполняются **только по явному действию владельца в интерфейсе**
(кнопки «Проверить подключение» / «Получить модели», модельная генерация
промпта, запуск PRO/DEEP). Бюджеты, блокировка неизвестной стоимости,
подтверждение плана (`confirm_hash`) и запрет автоматического платного
failover сохранены. Без явного действия пользователя приложение к моделям не
обращается.

Публичные без входа пути: `/login`, `/api/auth/login|status|logout` и иконки
`/favicon.ico`, `/favicon.svg`, `/apple-touch-icon.png`. Остальные страницы,
статика и API закрыты авторизацией.

### Первый вход и смена пароля

Пароль пользователя `owner` — в `~/gepa-studio/initial-password.txt` (прочитать:
`ssh -i ~/.ssh/psycholog-bot-deploy botdeploy@162.141.123.187 'cat ~/gepa-studio/initial-password.txt'`).
Сменить пароль:

```bash
cd ~/gepa-studio/app
HASH="$(~/gepa-studio/venv/bin/python -m gepa_studio.app --hash-password)"
# вставить полученный хеш в GEPA_STUDIO_AUTH_PASSWORD_HASH в ~/gepa-studio/env
nano ~/gepa-studio/env
systemctl --user restart gepa-studio.service
```

---

## Проверка

```bash
cd ~/gepa-studio/app
bash scripts/server/healthcheck.sh
systemctl --user status gepa-studio.service --no-pager
journalctl --user -u gepa-studio.service -n 50 --no-pager
ss -tln | grep 8765     # должен быть только 127.0.0.1:8765
```

`healthcheck.sh` проверяет: порт слушается только на loopback; `/login` → 200;
`/api/state` без входа → 401; `/` без входа → 302 на `/login`; юнит активен.

---

## Бэкап и откат

```bash
# бэкап данных (всегда перед изменениями):
bash ~/gepa-studio/app/scripts/server/backup.sh manual

# откат кода на предыдущий релиз (данные не трогаются):
bash ~/gepa-studio/app/scripts/server/rollback.sh
# откат на конкретный коммит:
bash ~/gepa-studio/app/scripts/server/rollback.sh <sha>
```

Восстановление данных из архива (только осознанно, с остановкой службы):

```bash
systemctl --user stop gepa-studio.service
tar -xzf ~/gepa-studio-backups/gepa-data-<STAMP>-<LABEL>.tar.gz -C ~/gepa-studio-data/
chmod -R go-rwx ~/gepa-studio-data
systemctl --user start gepa-studio.service
bash ~/gepa-studio/app/scripts/server/healthcheck.sh
```

`rollback.sh` перед откатом сам делает бэкап (`prerollback`).

---

## Reverse proxy и HTTPS (одноразовый root-шаг владельца)

Сейчас на сервере НЕТ nginx/certbot, порты 80/443 свободны, а `botdeploy` не
может ставить пакеты и занимать привилегированные порты (`net.ipv4.
ip_unprivileged_port_start=1024`, sudo — только два systemctl). Постоянные
sudo-права `botdeploy` НЕ расширяются; root-пароль в переписке не нужен.

**Исключение Ермеса (агент-тренажёр психолога).** На сервере работают
`psycholog-bot.service`, `hermes-proxy.service` (127.0.0.1:8645) и user-юнит
`support-bot.service`. Скрипт их не читает (кроме состояния/PID через
`systemctl show` — без конфигов и секретов), не изменяет, не запускает и не
перезапускает; их файлы, данные, секреты, порты и маршруты не затрагиваются.
Перед установкой скрипт выполняет read-only разведку: ищет существующие
reverse proxy (nginx/caddy/apache/haproxy/traefik/lighttpd), проверяет
зависимость юнитов Ермеса от прокси и упоминания Ермеса в конфигах прокси,
занятость портов 80/443, DNS. Если найден **чужой/общий** reverse proxy или
связь с Ермесом — скрипт **останавливается, ничего не меняя**, и объясняет
причину (HTTPS тогда настраивается вручную в существующем proxy без влияния
на Ермес). Пакеты ставятся только как новые (`--no-upgrade
--no-install-recommends`, `NEEDRESTART_MODE=l`), без `apt-get update/upgrade`;
на этом сервере симуляция apt: 0 обновлений, 10 новых пакетов
(nginx/certbot и python-зависимости certbot). Сервисные файлы Ермеса и
`gepa-studio.service` не пересекаются.

Всё делает один идемпотентный скрипт `scripts/server/setup_https_root.sh`
(лежит в репозитории на сервере после `deploy.sh`).

**Где выполнить:** административная консоль хостинга (root-shell/VNC/
веб-консоль сервера 162.141.123.187). Одна команда:

```bash
bash /home/botdeploy/gepa-studio/app/scripts/server/setup_https_root.sh
```

Необязательно указать email для Let's Encrypt (без него — без email):

```bash
GEPA_CERTBOT_EMAIL=you@example.com bash /home/botdeploy/gepa-studio/app/scripts/server/setup_https_root.sh
```

**Фактический результат первого root-запуска (2026-12-23):** сертификат Let's
Encrypt выдан на `gepa-studio.cc.cd` до 23.03.2027, автопродление проверено
(`certbot.timer` активен), HTTP→HTTPS 301 работает, `/login` → 200,
`/api/state` без входа → 401, снимок служб Ермеса до/после совпал.
**Один незакрытый хвост первого запуска:** `nginx` установлен и активен, но
остался `disabled` в systemd (apt-постскрипт запустил службу, но не включил
автозагрузку; в скрипте это исправлено — теперь он вызывает
`systemctl enable nginx`). Владельцу достаточно один раз выполнить в
административной консоли (без перезапуска чего-либо):

```bash
systemctl enable nginx
```

**Правки скрипта после первого запуска (проверены симуляцией, не повторным
боевым запуском):**

- проверка кандидата APT не использует ранний выход `grep -q` (ручная правка
  с прода сохранена в исходниках: разбор через `awk`, читающий вывод целиком —
  нет SIGPIPE/141 при `set -o pipefail`); весь разбор вывода APT идёт с
  `LC_ALL=C` (не зависит от локали);
- ожидание ACME-челленджа после `reload` — до 15 попыток с проверкой и
  HTTP-кода (200), и **содержимого** ответа (`acme-probe-ok`);
- `systemctl enable nginx` после установки пакетов (переживает перезагрузку);
- восстановление после частичной установки: допускается наш помеченный сайт
  ИЛИ стоковый nginx без чужих сайтов (`sites-enabled` пуст/только `default`
  без `proxy_pass`, пустой `conf.d`) — после откатанного сбоя повторный запуск
  продолжает работу; чужие конфиги по-прежнему означают остановку;
- откат при ошибке возвращает только файлы конфигурации (пакеты не удаляются,
  nginx останавливается/отключается, только если до запуска его не было;
  `certbot.timer` отключается, только если был неактивен).

Логика скрипта проверена изолированной симуляцией (подменные
apt/systemctl/nginx/certbot/openssl/curl/ss, без root): 10 сценариев, 45
проверок — свежая установка, идемпотентный повтор, частичная установка,
сбой certbot с откатом файлов и повтором, ретраи ACME, неверное содержимое
ACME, защита Ермеса (конфиг прокси / зависимость юнита), чужой прокси,
отсутствие кандидата APT, отказ при плане обновления пакетов.

Скрипт сам, по шагам, с проверками и остановкой при ошибке:

1. проверяет root, исходные файлы, что приложение слушает только
   `127.0.0.1:8765`;
2. read-only разведка (до любых изменений): снимок состояния служб Ермеса
   (только state/PID), зависимость юнитов Ермеса от прокси, упоминания
   Ермеса в конфигах существующих прокси, наличие чужих reverse proxy,
   конфликты `server_name gepa-studio.cc.cd`, занятость 80/443, DNS,
   кандидаты пакетов и симуляция apt (0 обновлений);
3. только после успешных проверок ставит `nginx` + `certbot`, если их нет
   (`--no-upgrade --no-install-recommends`, `NEEDRESTART_MODE=l`; при
   необходимости обновить общие пакеты — отказ) и делает резервную копию
   изменяемых файлов в `/var/backups/gepa-studio-https/<UTC-время>/`;
4. если сертификата ещё нет: включает **временный HTTP-конфиг только с
   ACME-челленджем** (`/.well-known/acme-challenge/`), проверяет ответ
   challenge через nginx (200), затем `certbot certonly --webroot`;
5. проверяет TLS-файлы сертификата: `fullchain.pem`/`privkey.pem` существуют,
   сертификат не просрочен, выдан на `gepa-studio.cc.cd`, ключ соответствует
   сертификату;
6. настраивает автопродление ТОЛЬКО для `gepa-studio.cc.cd`: renewal-конфиг
   webroot, deploy-hook
   `/etc/letsencrypt/renewal-hooks/deploy/gepa-studio-reload-nginx.sh`
   срабатывает только при `RENEWED_LINEAGE/RENEWED_DOMAINS == gepa-studio.cc.cd`
   (прочие сертификаты не трогает), проверяет hook на «чужом» и нашем
   сертификате, включает `certbot.timer` (если был неактивен), выполняет
   `certbot renew --dry-run --cert-name gepa-studio.cc.cd` (без общего renew)
   и включает автозагрузку nginx (`systemctl enable nginx`);
   чужие renewal-конфиги и hooks не изменяются;
7. только после этого ставит полный HTTPS-конфиг
   (`/etc/nginx/sites-available/gepa-studio` + snippet
   `/etc/nginx/snippets/gepa-studio-ssl.conf`), проверяет `nginx -t`,
   делает `systemctl reload nginx`;
8. проверяет результат: HTTP→HTTPS 301, `https://gepa-studio.cc.cd/login` → 200,
   `/api/state` без входа → 401, чужой Host → 403, сертификат nginx
   проверяется по цепочке/имени, порт 8765 остаётся только на loopback.

При любой ошибке скрипт восстанавливает **только файлы конфигурации** из
резервной копии (сообщение в консоли указывает каталог) и честно пишет, что
пакеты не удаляются; если nginx до запуска не было, он останавливается и
отключается; если `certbot.timer` до запуска был неактивен — отключается.
Чужой nginx/общий proxy скрипт не перезагружает (до любых изменений вообще к
нему не прикасается). Повторный запуск безопасен: существующий валидный
сертификат не запрашивается заново, конфиги переустанавливаются
идемпотентно; после откатанного сбоя (стоковый nginx без чужих сайтов)
повторный запуск продолжает установку.

Скрипт НЕ меняет SSH-доступ, firewall, sudoers, не останавливает чужие службы
(`psycholog-bot`, `hermes-proxy` не затрагиваются), не отключает Host/Origin
защиту и не использует CORS `*`. Секреты в вывод не попадают.

После успешного запуска проверка (уже без root):

```bash
curl -sI http://gepa-studio.cc.cd/ | head -3                          # 301 -> https
curl -s -o /dev/null -w '%{http_code}\n' https://gepa-studio.cc.cd/login          # 200
curl -s -o /dev/null -w '%{http_code}\n' https://gepa-studio.cc.cd/api/state      # 401
ss -tln | grep 8765                                                   # только 127.0.0.1:8765
```

Защита Host/Origin не отключается: приложение принимает
`Host: gepa-studio.cc.cd` и `Origin: https://gepa-studio.cc.cd`
(`--public-url`), посторонние Host/Origin получают 403. Отладочные интерфейсы
(docs/openapi) отключены.

Если сертификат и proxy уже есть в инфраструктуре — достаточно
проксировать `127.0.0.1:8765` с передачей `Host` и `X-Forwarded-Proto: https`.

## Ограничения этого выпуска

- Один активный запуск за раз (архитектура RunManager), автоматического
  повтора платных шагов нет.
- Облачный режим включён (`--enable-live` в юните). Провайдеры без ключа —
  NOT CONFIGURED; статус TESTED появляется только после реального успешного
  вызова. Ключи и подключения добавляет владелец в разделе «ИИ-провайдеры и
  модели»; сетевые запросы выполняются только по явному действию в интерфейсе.
- Регистрация пользователей/мультиарендность отсутствуют: один владелец,
  один логин (cookie-сессия, HttpOnly, SameSite=Strict, Secure при HTTPS).
- Данные в SQLite на диске сервера: бэкап — руками/скриптом (таймера нет).
