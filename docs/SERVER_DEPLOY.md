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

Без `--enable-live`: живые вызовы моделей выключены, расход невозможен.
Авторизация обязательна (публичный URL без настроек входа не стартует).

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

## Reverse proxy и HTTPS (нужен root — шаг владельца)

Сейчас на сервере НЕТ nginx/caddy/certbot, порты 80/443 свободны, а
`botdeploy` не может занять привилегированные порты и ставить пакеты
(`net.ipv4.ip_unprivileged_port_start=1024`, sudo — только два systemctl).
Поэтому внешний HTTPS-адрес включается так (от root):

```bash
# 1. Пакеты
apt-get update && apt-get install -y nginx certbot python3-certbot-nginx

# 2. Каталог для ACME-проверки
mkdir -p /var/www/gepa-studio-acme

# 3. Временный HTTP-конфиг (только ACME), получить сертификат
#    (пример: /etc/nginx/sites-available/gepa-studio — из репозитория,
#     scripts/server/nginx-gepa-studio.conf; на этапе получения сертификата
#     раскомментировать/использовать блок server на 80 с location ACME)
certbot certonly --webroot -w /var/www/gepa-studio-acme -d gepa-studio.cc.cd

# 4. Полный конфиг сайта и включение
cp /home/botdeploy/gepa-studio/app/scripts/server/nginx-gepa-studio.conf \
   /etc/nginx/sites-available/gepa-studio
ln -s /etc/nginx/sites-available/gepa-studio /etc/nginx/sites-enabled/gepa-studio
nginx -t && systemctl reload nginx

# 5. Автопродление сертификата уже включено пакетом certbot (systemd timer);
#    проверка: certbot renew --dry-run
```

После этого:

```bash
curl -sI http://gepa-studio.cc.cd/ | head -3      # 301 -> https
curl -s -o /dev/null -w '%{http_code}\n' https://gepa-studio.cc.cd/login   # 200
curl -s -o /dev/null -w '%{http_code}\n' https://gepa-studio.cc.cd/api/state # 401
```

Защита Host/Origin при этом НЕ отключается: приложение принимает
`Host: gepa-studio.cc.cd` и `Origin: https://gepa-studio.cc.cd`
(`--public-url`), посторонние Host/Origin получают 403. CORS `*` не
используется. Отладочные интерфейсы (docs/openapi) отключены.

Если сертификат и proxy уже есть в инфраструктуре — достаточно
проксировать `127.0.0.1:8765` с передачей `Host` и `X-Forwarded-Proto: https`.

---

## Ограничения этого выпуска

- Один активный запуск за раз (архитектура RunManager), автоматического
  повтора платных шагов нет.
- Живые вызовы моделей выключены (`--enable-live` не передан). Провайдеры
  без ключа — NOT CONFIGURED; ни один провайдер не TESTED.
- Регистрация пользователей/мультиарендность отсутствуют: один владелец,
  один логин (cookie-сессия, HttpOnly, SameSite=Strict, Secure при HTTPS).
- Данные в SQLite на диске сервера: бэкап — руками/скриптом (таймера нет).
