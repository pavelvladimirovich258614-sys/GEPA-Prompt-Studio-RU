#!/usr/bin/env bash
# setup_https_root.sh — одноразовый административный шаг: HTTPS для
# закрытого экземпляра GEPA-Prompt-Studio-RU (gepa-studio.cc.cd).
#
# ЗАПУСК ТОЛЬКО ОТ ROOT (административная консоль хостинга). Скрипт НЕ
# меняет SSH-доступ, firewall, sudoers, не останавливает чужие службы и не
# трогает другие сайты. Порт приложения 8765 остаётся только на loopback.
#
# Последовательность (повторный запуск безопасен):
#   1. проверки: root, пакеты nginx/certbot, конфликты конфигов и портов;
#   2. резервная копия изменяемых файлов nginx/letsencrypt;
#   3. HTTP-конфиг ТОЛЬКО для ACME-проверки + проверка доступности challenge;
#   4. получение сертификата (certbot webroot) и проверка TLS-файлов;
#   5. обновление: deploy-hook перезагрузки nginx, certbot.timer,
#      проверка `certbot renew --dry-run`;
#   6. включение полного HTTPS-конфига (с snippet TLS-параметров),
#      nginx -t, reload;
#   7. проверка результата (редирект 80->443, сертификат, /login, 401).
#
# Использование (из административной консоли):
#   bash /home/botdeploy/gepa-studio/app/scripts/server/setup_https_root.sh
# Необязательная почта для Let's Encrypt (без неё — без email):
#   GEPA_CERTBOT_EMAIL=you@example.com bash .../setup_https_root.sh
#
# Восстановление при неудаче: скрипт сам возвращает конфиги из резервной
# копии (каталог /var/backups/gepa-studio-https/<время>/).
set -euo pipefail

DOMAIN="${GEPA_DOMAIN:-gepa-studio.cc.cd}"
APP_PORT="${GEPA_PORT:-8765}"
ACME_ROOT="/var/www/gepa-studio-acme"
SITE_NAME="gepa-studio"
SITE_AVAIL="/etc/nginx/sites-available/${SITE_NAME}"
SITE_ENABLED="/etc/nginx/sites-enabled/${SITE_NAME}"
SSL_SNIPPET="/etc/nginx/snippets/gepa-studio-ssl.conf"
CERT_DIR="/etc/letsencrypt/live/${DOMAIN}"
RENEWAL_CONF="/etc/letsencrypt/renewal/${DOMAIN}.conf"
RENEWAL_HOOK="/etc/letsencrypt/renewal-hooks/deploy/gepa-studio-reload-nginx.sh"
BACKUP_ROOT="/var/backups/gepa-studio-https"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_SITE="${SCRIPT_DIR}/nginx-gepa-studio.conf"
SRC_SSL="${SCRIPT_DIR}/nginx-gepa-studio-ssl.conf"

STAGE="старт"
BACKUP_DIR=""
NGINX_WAS_ACTIVE=0

say() { printf '== %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }

# ---------------------------------------------------------------------------
# Восстановление при ошибке
# ---------------------------------------------------------------------------

restore_from_backup() {
    local dir="$1"
    [ -n "$dir" ] && [ -d "$dir" ] || return 0
    if [ -f "$dir/files.tar.gz" ]; then
        tar -xzf "$dir/files.tar.gz" -C /
    fi
    if [ -f "$dir/absent.list" ]; then
        while IFS= read -r path; do
            [ -n "$path" ] && rm -f -- "$path" 2>/dev/null || true
        done < "$dir/absent.list"
    fi
    if command -v nginx >/dev/null 2>&1; then
        if nginx -t >/dev/null 2>&1; then
            if systemctl is-active --quiet nginx; then
                systemctl reload nginx >/dev/null 2>&1 || true
            elif [ "$NGINX_WAS_ACTIVE" -eq 1 ]; then
                systemctl start nginx >/dev/null 2>&1 || true
            fi
        else
            warn "после восстановления конфиг nginx не проходит nginx -t"
        fi
    fi
}

# Общий отчёт об ошибке + откат конфигов из резервной копии.
rollback_and_report() {
    local message="$1"
    set +e
    printf '\nFAIL: %s\n' "$message" >&2
    if [ -n "$BACKUP_DIR" ] && [ -d "$BACKUP_DIR" ]; then
        printf 'Восстанавливаю конфигурацию из резервной копии: %s\n' "$BACKUP_DIR" >&2
        restore_from_backup "$BACKUP_DIR"
        printf 'Конфигурация nginx возвращена к состоянию до запуска скрипта.\n' >&2
        printf 'Приложение на 127.0.0.1:%s не изменялось.\n' "$APP_PORT" >&2
    fi
    printf 'Повторный запуск безопасен: устраните причину и запустите скрипт снова.\n' >&2
}

die() { rollback_and_report "$*"; exit 1; }

on_error() {
    local rc=$?
    rollback_and_report "шаг «${STAGE}» завершился с ошибкой (код $rc)"
    exit "$rc"
}
trap on_error ERR

# ---------------------------------------------------------------------------
# 1. Проверки окружения
# ---------------------------------------------------------------------------

STAGE="проверка root"
[ "$(id -u)" -eq 0 ] || die "запускайте от root (административная консоль хостинга)"

STAGE="проверка исходных файлов"
[ -f "$SRC_SITE" ] || die "не найден конфиг сайта: $SRC_SITE"
[ -f "$SRC_SSL" ] || die "не найден TLS-snippet: $SRC_SSL"
command -v curl >/dev/null 2>&1 || die "нужен curl"

STAGE="проверка службы приложения"
if ! ss -tln 2>/dev/null | grep -q "127\.0\.0\.1:${APP_PORT} "; then
    die "приложение не слушает 127.0.0.1:${APP_PORT}: сначала поднимите gepa-studio.service (botdeploy)"
fi

STAGE="установка пакетов nginx и certbot"
NEED_APT=0
command -v nginx >/dev/null 2>&1 || NEED_APT=1
command -v certbot >/dev/null 2>&1 || NEED_APT=1
if [ "$NEED_APT" -eq 1 ]; then
    export DEBIAN_FRONTEND=noninteractive
    apt-get update -qq
    apt-get install -y -qq nginx certbot ca-certificates openssl >/dev/null
fi
command -v nginx >/dev/null 2>&1 || die "nginx не установлен после apt-get install"
command -v certbot >/dev/null 2>&1 || die "certbot не установлен после apt-get install"
if systemctl is-active --quiet nginx; then
    NGINX_WAS_ACTIVE=1
fi
say "nginx: $(nginx -v 2>&1 | sed 's/^nginx version: //') · certbot: $(certbot --version 2>&1 | head -1)"

STAGE="проверка конфликтующих сайтов"
# Считаем конфликтом чужой конфиг, который уже объявляет наш домен в server_name.
CONFLICTS="$(grep -RIsE --include='*' "(^|[[:space:]])server_name[^;]*\\b${DOMAIN}\\b" \
    /etc/nginx/sites-enabled /etc/nginx/conf.d /etc/nginx/nginx.conf 2>/dev/null \
    | grep -v "^${SITE_ENABLED}:" | grep -v "^${SITE_AVAIL}:" || true)"
if [ -n "$CONFLICTS" ]; then
    printf '%s\n' "$CONFLICTS" >&2
    die "домен ${DOMAIN} уже объявлен в чужом конфиге nginx (см. список выше): скрипт не перезаписывает неизвестные конфигурации"
fi

STAGE="проверка занятых портов 80/443"
BUSY_PORTS="$(ss -tlnpHp 2>/dev/null | awk '$4 ~ /:(80|443)$/ {print $0}' || true)"
if [ -n "$BUSY_PORTS" ]; then
    NON_NGINX="$(printf '%s\n' "$BUSY_PORTS" | grep -v 'users:(("nginx"' || true)"
    if [ -n "$NON_NGINX" ]; then
        printf '%s\n' "$NON_NGINX" >&2
        die "порты 80/443 заняты не nginx: освободите их или разберитесь вручную"
    fi
fi

STAGE="проверка DNS"
DNS_IP="$(getent ahostsv4 "$DOMAIN" 2>/dev/null | awk '{print $1; exit}' || true)"
A_IP="$(getent ahosts "$DOMAIN" 2>/dev/null | awk '{print $1}' | sort -u | tr '\n' ' ' || true)"
say "DNS ${DOMAIN}: ${A_IP:-(не разрешается)}"
if [ -z "$DNS_IP" ]; then
    die "домен ${DOMAIN} не разрешается в IPv4 — проверьте A-запись"
fi

# ---------------------------------------------------------------------------
# 2. Резервная копия изменяемых файлов
# ---------------------------------------------------------------------------

STAGE="резервная копия"
umask 077
BACKUP_DIR="${BACKUP_ROOT}/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$BACKUP_DIR" "$BACKUP_ROOT"
chmod 700 "$BACKUP_ROOT" "$BACKUP_DIR"
: > "$BACKUP_DIR/absent.list"

TARGETS=("$SITE_AVAIL" "$SITE_ENABLED" "$SSL_SNIPPET" "$RENEWAL_HOOK")
EXISTING_REL=()
for t in "${TARGETS[@]}"; do
    if [ -e "$t" ] || [ -L "$t" ]; then
        EXISTING_REL+=("${t#/}")
    else
        printf '%s\n' "$t" >> "$BACKUP_DIR/absent.list"
    fi
done
if [ "${#EXISTING_REL[@]}" -gt 0 ]; then
    tar -czf "$BACKUP_DIR/files.tar.gz" -C / "${EXISTING_REL[@]}"
fi
say "резервная копия: $BACKUP_DIR"

# ---------------------------------------------------------------------------
# 3–4. ACME: HTTP-конфиг -> проверка challenge -> сертификат
# ---------------------------------------------------------------------------

cert_ready() {
    local text
    [ -s "${CERT_DIR}/fullchain.pem" ] && [ -s "${CERT_DIR}/privkey.pem" ] || return 1
    openssl x509 -in "${CERT_DIR}/fullchain.pem" -noout -checkend 0 >/dev/null 2>&1 || return 1
    text="$(openssl x509 -in "${CERT_DIR}/fullchain.pem" -noout -text 2>/dev/null || true)"
    case "$text" in
        *"DNS:${DOMAIN}"*) return 0 ;;
        *) return 1 ;;
    esac
}

# Код ответа curl с повторами (после reload nginx обычно готов сразу,
# но 1-2 секунды на всякий случай ждём). Аргументы: ожидаемый код + curl ...
curl_code_retry() {
    local expected="$1"; shift
    local code="" _i
    for _i in 1 2 3 4 5 6 7 8 9 10; do
        code="$(curl -sS -o /dev/null -w '%{http_code}' "$@" 2>/dev/null || true)"
        if [ "$code" = "$expected" ]; then
            printf '%s' "$code"
            return 0
        fi
        sleep 1
    done
    printf '%s' "$code"
}

install_http_only_config() {
    local tmp
    tmp="$(mktemp)"
    cat > "$tmp" <<EOF
# Временный HTTP-конфиг GEPA-Prompt-Studio-RU: ТОЛЬКО ACME-проверка.
# После получения сертификата setup_https_root.sh заменит его полным HTTPS-конфигом.
server {
    listen 80;
    listen [::]:80;
    server_name ${DOMAIN};

    location /.well-known/acme-challenge/ {
        root ${ACME_ROOT};
        default_type text/plain;
    }

    location / {
        return 404;
    }
}
EOF
    install -m 644 "$tmp" "$SITE_AVAIL"
    rm -f "$tmp"
    ln -sfn "../sites-available/${SITE_NAME}" "$SITE_ENABLED"
    STAGE="nginx -t (ACME-конфиг)"
    nginx -t
    if systemctl is-active --quiet nginx; then
        systemctl reload nginx
    else
        systemctl enable --now nginx >/dev/null 2>&1 || systemctl start nginx
        NGINX_WAS_ACTIVE=1
    fi
}

STAGE="каталог ACME"
mkdir -p "${ACME_ROOT}/.well-known/acme-challenge"
chmod 755 "$ACME_ROOT" "${ACME_ROOT}/.well-known" "${ACME_ROOT}/.well-known/acme-challenge"

if cert_ready; then
    say "действующий сертификат для ${DOMAIN} уже есть — получение пропускаем"
else
    STAGE="HTTP-конфиг для ACME"
    say "включаю временный HTTP-конфиг только для ACME-проверки"
    install_http_only_config

    STAGE="проверка ACME challenge"
    PROBE="probe-$$-$(date +%s)"
    printf 'acme-probe-ok\n' > "${ACME_ROOT}/.well-known/acme-challenge/${PROBE}"
    chmod 644 "${ACME_ROOT}/.well-known/acme-challenge/${PROBE}"
    CHALLENGE_CODE="$(curl -s -o /tmp/gepa-acme-probe.$$ -w '%{http_code}' \
        -H "Host: ${DOMAIN}" \
        "http://127.0.0.1/.well-known/acme-challenge/${PROBE}" || true)"
    CHALLENGE_BODY="$(cat /tmp/gepa-acme-probe.$$ 2>/dev/null || true)"
    rm -f "/tmp/gepa-acme-probe.$$" "${ACME_ROOT}/.well-known/acme-challenge/${PROBE}"
    if [ "$CHALLENGE_CODE" != "200" ] || [ "$CHALLENGE_BODY" != "acme-probe-ok" ]; then
        die "ACME challenge недоступен через nginx (код ${CHALLENGE_CODE}): проверьте DNS A, порт 80 и логи nginx"
    fi
    say "ACME challenge отвечает: HTTP 200"

    STAGE="получение сертификата Let's Encrypt"
    CERTBOT_ARGS=(
        certonly --webroot --webroot-path "$ACME_ROOT"
        --domain "$DOMAIN" --cert-name "$DOMAIN"
        --non-interactive --agree-tos
    )
    if [ -n "${GEPA_CERTBOT_EMAIL:-}" ]; then
        CERTBOT_ARGS+=(--email "$GEPA_CERTBOT_EMAIL")
    else
        CERTBOT_ARGS+=(--register-unsafely-without-email)
    fi
    if ! certbot "${CERTBOT_ARGS[@]}"; then
        die "certbot не смог получить сертификат для ${DOMAIN}"
    fi
fi

STAGE="проверка TLS-файлов сертификата"
[ -s "${CERT_DIR}/fullchain.pem" ] || die "нет файла ${CERT_DIR}/fullchain.pem"
[ -s "${CERT_DIR}/privkey.pem" ] || die "нет файла ${CERT_DIR}/privkey.pem"
openssl x509 -in "${CERT_DIR}/fullchain.pem" -noout -checkend 0 >/dev/null 2>&1 \
    || die "сертификат ${CERT_DIR}/fullchain.pem просрочен"
CERT_TEXT="$(openssl x509 -in "${CERT_DIR}/fullchain.pem" -noout -text 2>/dev/null || true)"
case "$CERT_TEXT" in
    *"DNS:${DOMAIN}"*) ;;
    *) die "сертификат не выдан для ${DOMAIN}" ;;
esac
openssl x509 -in "${CERT_DIR}/fullchain.pem" -noout -subject -issuer -dates \
    | sed 's/^/    /'
# Приватный ключ должен соответствовать сертификату.
CERT_PUB="$(openssl x509 -in "${CERT_DIR}/fullchain.pem" -noout -pubkey | openssl sha256)"
KEY_PUB="$(openssl pkey -in "${CERT_DIR}/privkey.pem" -pubout | openssl sha256)"
[ "$CERT_PUB" = "$KEY_PUB" ] || die "приватный ключ не соответствует сертификату"
say "TLS-файлы проверены: сертификат и ключ соответствуют, домен совпадает"

# ---------------------------------------------------------------------------
# 5. Автопродление: renewal-конфиг, hook перезагрузки nginx, таймер, dry-run
# ---------------------------------------------------------------------------

STAGE="настройка автопродления"
[ -f "$RENEWAL_CONF" ] || die "нет конфигурации продления ${RENEWAL_CONF} (certbot certonly должен её создать)"
grep -qiE '^authenticator[[:space:]]*=[[:space:]]*webroot' "$RENEWAL_CONF" \
    || die "в ${RENEWAL_CONF} не указан authenticator=webroot: продление не сможет пройти проверку"
grep -q "${ACME_ROOT}" "$RENEWAL_CONF" \
    || die "в ${RENEWAL_CONF} не указан webroot ${ACME_ROOT}: продление не сможет пройти проверку"

mkdir -p "$(dirname "$RENEWAL_HOOK")"
HOOK_TMP="$(mktemp)"
cat > "$HOOK_TMP" <<'EOF'
#!/bin/sh
# Перезагрузка nginx после обновления сертификата Let's Encrypt.
# Сначала проверка конфига: при ошибке nginx не перезагружается.
set -eu
nginx -t -q
systemctl reload nginx
EOF
install -m 755 "$HOOK_TMP" "$RENEWAL_HOOK"
rm -f "$HOOK_TMP"

systemctl enable --now certbot.timer >/dev/null 2>&1 || true
if ! systemctl is-active --quiet certbot.timer; then
    warn "certbot.timer не активен — проверьте автопродление: systemctl status certbot.timer"
fi

STAGE="проверка hook перезагрузки nginx"
sh -n "$RENEWAL_HOOK"
"$RENEWAL_HOOK"

STAGE="проверка certbot renew --dry-run"
if ! certbot renew --dry-run --quiet --non-interactive --no-random-sleep-on-renew; then
    die "certbot renew --dry-run завершился с ошибкой: автопродление не проверено"
fi
say "автопродление проверено: renewal-конфиг webroot, hook перезагрузки nginx, dry-run OK"

# ---------------------------------------------------------------------------
# 6. Полный HTTPS-конфиг
# ---------------------------------------------------------------------------

STAGE="установка TLS-snippet"
mkdir -p "$(dirname "$SSL_SNIPPET")"
install -m 644 "$SRC_SSL" "$SSL_SNIPPET"

STAGE="установка HTTPS-конфига сайта"
install -m 644 "$SRC_SITE" "$SITE_AVAIL"
ln -sfn "../sites-available/${SITE_NAME}" "$SITE_ENABLED"

STAGE="nginx -t (HTTPS-конфиг)"
# Все файлы, на которые ссылается конфиг, должны существовать до reload.
for f in "${CERT_DIR}/fullchain.pem" "${CERT_DIR}/privkey.pem" "$SSL_SNIPPET" "$ACME_ROOT"; do
    [ -e "$f" ] || die "отсутствует файл, на который ссылается конфиг: $f"
done
nginx -t

STAGE="перезагрузка nginx"
systemctl reload nginx

# ---------------------------------------------------------------------------
# 7. Проверка результата
# ---------------------------------------------------------------------------

STAGE="проверка результата"
HTTP_CODE="$(curl_code_retry 301 -H "Host: ${DOMAIN}" http://127.0.0.1/login)"
[ "$HTTP_CODE" = "301" ] || die "HTTP не перенаправляет на HTTPS (код ${HTTP_CODE})"
HTTP_LOC="$(curl -s -o /dev/null -w '%{redirect_url}' -H "Host: ${DOMAIN}" http://127.0.0.1/login || true)"
case "$HTTP_LOC" in
    "https://${DOMAIN}/login") ;;
    *) die "неожиданный редирект HTTP->HTTPS: ${HTTP_LOC}" ;;
esac
say "HTTP -> HTTPS: 301 ${HTTP_LOC}"

HTTPS_CODE="$(curl_code_retry 200 --resolve "${DOMAIN}:443:127.0.0.1" "https://${DOMAIN}/login")"
[ "$HTTPS_CODE" = "200" ] || die "HTTPS /login вернул ${HTTPS_CODE} (ожидалось 200)"
say "HTTPS /login -> 200"

API_CODE="$(curl_code_retry 401 --resolve "${DOMAIN}:443:127.0.0.1" "https://${DOMAIN}/api/state")"
[ "$API_CODE" = "401" ] || die "HTTPS /api/state без входа вернул ${API_CODE} (ожидалось 401)"
say "HTTPS /api/state без входа -> 401"

HOST_CODE="$(curl_code_retry 403 --resolve "${DOMAIN}:443:127.0.0.1" -H "Host: evil.example" \
    "https://${DOMAIN}/api/state")"
[ "$HOST_CODE" = "403" ] || die "чужой Host не отклонён приложением (код ${HOST_CODE}, ожидалось 403)"
say "чужой Host отклонён приложением: код 403"

if ! echo | openssl s_client -connect 127.0.0.1:443 -servername "${DOMAIN}" \
        -verify_return_error -verify_hostname "${DOMAIN}" >/dev/null 2>&1; then
    die "TLS-сертификат nginx не проходит проверку цепочки/имени для ${DOMAIN}"
fi
CERT_LINE="$(echo | openssl s_client -connect 127.0.0.1:443 -servername "${DOMAIN}" 2>/dev/null \
    | openssl x509 -noout -subject -issuer -dates 2>/dev/null | tr '\n' ' ' || true)"
printf '%s\n' "$CERT_LINE" | grep -q "${DOMAIN}" || die "nginx отдаёт сертификат не для ${DOMAIN}"
say "сертификат, который отдаёт nginx: ${CERT_LINE}"

LISTEN_8765="$(ss -tlnpH 2>/dev/null | awk -v p=":${APP_PORT}" '$4 ~ p"$" {print $4}' || true)"
if echo "$LISTEN_8765" | grep -qvE '^127\.0\.0\.1:' ; then
    die "порт ${APP_PORT} слушает не только loopback: ${LISTEN_8765}"
fi
say "порт ${APP_PORT} по-прежнему только на loopback"

say "ГОТОВО: https://${DOMAIN}/ открыт, авторизация обязательна."
say "Резервная копия конфигов до запуска: ${BACKUP_DIR}"
say "Откат вручную: cp файлов из ${BACKUP_DIR}/files.tar.gz (tar -xzf ... -C /) и systemctl reload nginx"
