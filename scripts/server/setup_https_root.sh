#!/usr/bin/env bash
# setup_https_root.sh — одноразовый административный шаг: HTTPS для
# ЗАКРЫТОГО экземпляра GEPA-Prompt-Studio-RU (gepa-studio.cc.cd).
#
# ЗАПУСК ТОЛЬКО ОТ ROOT (административная консоль хостинга).
#
# ЖЁСТКОЕ ИСКЛЮЧЕНИЕ: на сервере работает агент-тренажёр психолога (Ермес):
# psycholog-bot.service, hermes-proxy.service, support-bot.service и их
# файлы/данные/конфигурации/секреты/порты. Скрипт НЕ читает их конфиги и
# НЕ изменяет их. Скрипт НЕ меняет SSH-доступ, firewall, sudoers; НЕ делает
# apt upgrade/update и не обновляет уже установленные пакеты; НЕ перезапускает
# чужие службы. Порт приложения 8765 остаётся только на loopback.
#
# Если обнаружен существующий reverse proxy (nginx/caddy/apache/haproxy/…),
# не созданный этим скриптом, или связь Ермеса с nginx/портами 80/443 —
# скрипт ОСТАНАВЛИВАЕТСЯ, ничего не меняя, и объясняет связь.
#
# Порядок действий (повторный запуск безопасен):
#   1. проверка root и исходных файлов;
#   2. read-only разведка: порты 80/443, чужие reverse proxy, зависимости и
#      процессы Ермеса, DNS (без чтения секретов);
#   3. установка nginx/certbot ТОЛЬКО если их нет и только как новых пакетов
#      (--no-upgrade --no-install-recommends, NEEDRESTART_MODE=l);
#   4. резервная копия изменяемых файлов конфигурации;
#   5. HTTP-конфиг ТОЛЬКО для ACME-проверки + проверка challenge;
#   6. сертификат certbot webroot (только gepa-studio.cc.cd) + проверка TLS-файлов;
#   7. автопродление ТОЛЬКО для сертификата gepa-studio.cc.cd: deploy-hook
#      срабатывает только на этот сертификат; проверка ограниченного renew;
#   8. полный HTTPS-конфиг + nginx -t + reload;
#   9. проверки результата и контроль неизменности служб Ермеса.
#
# Использование (из административной консоли):
#   bash /home/botdeploy/gepa-studio/app/scripts/server/setup_https_root.sh
# Необязательная почта Let's Encrypt:
#   GEPA_CERTBOT_EMAIL=you@example.com bash .../setup_https_root.sh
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
# Метка «нашего» конфига: позволяет отличить свой ранее установленный сайт
# от чужого reverse proxy при повторном запуске.
SITE_MARKER="GEPA-Prompt-Studio-RU"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
SRC_SITE="${SCRIPT_DIR}/nginx-gepa-studio.conf"
SRC_SSL="${SCRIPT_DIR}/nginx-gepa-studio-ssl.conf"

# Службы/процессы Ермеса (агент-тренажёр психолога) — только read-only обзор.
HERMES_UNITS=("psycholog-bot.service" "hermes-proxy.service" "support-bot.service")
HERMES_MARKERS=("hermes" "psycholog" "support-bot" "8645")
PROXY_BINS=("nginx" "caddy" "apache2" "haproxy" "traefik" "lighttpd")

STAGE="старт"
BACKUP_DIR=""
NGINX_WAS_PRESENT=0
NGINX_WAS_ACTIVE=0
CERTBOT_WAS_PRESENT=0
CERTBOT_TIMER_WAS_ACTIVE=0
FILES_TOUCHED=0
HERMES_STATE_BEFORE=""

say() { printf '== %s\n' "$*"; }
warn() { printf 'WARN: %s\n' "$*" >&2; }

# ---------------------------------------------------------------------------
# Восстановление ФАЙЛОВ при ошибке (не пакетов/таймеров/служб)
# ---------------------------------------------------------------------------

restore_files_from_backup() {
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
}

rollback_and_report() {
    local message="$1"
    set +e
    printf '\nFAIL: %s\n' "$message" >&2
    printf 'Откатываю ТОЛЬКО ФАЙЛЫ конфигурации, изменённые этим запуском (пакеты не удаляются).\n' >&2
    if [ -n "$BACKUP_DIR" ] && [ -d "$BACKUP_DIR" ]; then
        restore_files_from_backup "$BACKUP_DIR"
        printf 'Файлы конфигурации восстановлены из: %s\n' "$BACKUP_DIR" >&2
    fi
    # Службу nginx трогаем ТОЛЬКО если этот запуск реально менял файлы
    # (до любых изменений мы к чужому/существующему nginx не прикасаемся).
    if [ "$FILES_TOUCHED" -eq 1 ] && command -v nginx >/dev/null 2>&1; then
        if [ "$NGINX_WAS_PRESENT" -eq 0 ]; then
            systemctl stop nginx >/dev/null 2>&1 || true
            systemctl disable nginx >/dev/null 2>&1 || true
            printf 'nginx остановлен и отключён (до запуска его не было; сам пакет остался установлен).\n' >&2
        elif nginx -t >/dev/null 2>&1; then
            systemctl reload nginx >/dev/null 2>&1 || true
        else
            printf 'ПРЕДУПРЕЖДЕНИЕ: после восстановления nginx -t не проходит — проверьте конфиги.\n' >&2
        fi
    fi
    # Таймер certbot возвращаем в неактивное состояние, только если он был
    # неактивен до запуска (и мы его включили).
    if [ "$CERTBOT_TIMER_WAS_ACTIVE" -eq 0 ] && systemctl is-active --quiet certbot.timer 2>/dev/null; then
        systemctl disable --now certbot.timer >/dev/null 2>&1 || true
        printf 'certbot.timer отключён (до запуска был неактивен).\n' >&2
    fi
    printf 'Службы Ермеса (psycholog-bot, hermes-proxy, support-bot) скрипт не запускал и не перезапускал.\n' >&2
    printf 'Повторный запуск безопасен: устраните причину и запустите скрипт снова.\n' >&2
    exit "${2:-1}"
}

die() { rollback_and_report "$*" 1; }

on_error() {
    local rc=$?
    rollback_and_report "шаг «${STAGE}» завершился с ошибкой (код $rc)" "$rc"
}
trap on_error ERR

# ---------------------------------------------------------------------------
# Вспомогательные функции (read-only)
# ---------------------------------------------------------------------------

# Снимок состояния служб Ермеса без секретов: только ID/состояние/PID.
_unit_state_line() {
    local u="$1" state pid
    if systemctl cat "$u" >/dev/null 2>&1; then
        state="$(systemctl show "$u" -p ActiveState --value 2>/dev/null || true)"
        pid="$(systemctl show "$u" -p MainPID --value 2>/dev/null || true)"
        printf '%s=%s(pid=%s);' "$u" "${state:-unknown}" "${pid:-0}"
        return 0
    fi
    if systemctl --user -M "botdeploy@" cat "$u" >/dev/null 2>&1; then
        # user-юнит botdeploy (support-bot): только состояние и PID, без конфигов/секретов
        state="$(systemctl --user -M "botdeploy@" show "$u" -p ActiveState --value 2>/dev/null || true)"
        pid="$(systemctl --user -M "botdeploy@" show "$u" -p MainPID --value 2>/dev/null || true)"
        printf '%s=%s(pid=%s);' "$u" "${state:-unknown}" "${pid:-0}"
        return 0
    fi
    printf '%s=n/a;' "$u"
}

hermes_snapshot() {
    local u
    for u in "${HERMES_UNITS[@]}"; do
        _unit_state_line "$u"
    done
}

# Есть ли обратная зависимость юнита Ермеса от прокси-служб?
hermes_depends_on_proxy() {
    local u props
    for u in "${HERMES_UNITS[@]}"; do
        props=""
        if systemctl cat "$u" >/dev/null 2>&1; then
            props="$(systemctl show "$u" -p Requires -p Wants -p After -p Before -p BindsTo -p PartOf -p Requisite 2>/dev/null || true)"
        elif systemctl --user -M "botdeploy@" cat "$u" >/dev/null 2>&1; then
            props="$(systemctl --user -M "botdeploy@" show "$u" -p Requires -p Wants -p After -p Before -p BindsTo -p PartOf -p Requisite 2>/dev/null || true)"
        fi
        case "$props" in
            *nginx*|*caddy*|*apache*|*haproxy*|*traefik*|*lighttpd*) return 0 ;;
        esac
    done
    return 1
}

# Конфиги существующего reverse proxy упоминают Ермеса (порт/имена)?
proxy_configs_mention_hermes() {
    local dir file marker found=1
    for dir in /etc/nginx /etc/caddy /etc/apache2 /etc/haproxy /etc/traefik; do
        [ -d "$dir" ] || continue
        for marker in "${HERMES_MARKERS[@]}"; do
            if grep -RIsF --include='*' "$marker" "$dir" >/dev/null 2>&1; then
                found=0
                printf '  признак «%s» найден в %s\n' "$marker" "$dir" >&2
                break
            fi
        done
    done
    return "$found"  # 0 = найдено (общая служба), 1 = чисто
}

# Стоковый nginx без чужой конфигурации: sites-enabled пуст или содержит
# только стандартный default Ubuntu (server_name _;, без proxy_pass),
# conf.d пуст, в sites-available нет других сайтов. Это состояние после
# неудачной первой установки (наш конфиг откатан) — повтор можно продолжать.
nginx_is_pristine() {
    local f base
    [ -d /etc/nginx ] || return 1
    if [ -d /etc/nginx/conf.d ]; then
        for f in /etc/nginx/conf.d/*; do
            [ -e "$f" ] || continue
            return 1
        done
    fi
    if [ -d /etc/nginx/sites-enabled ]; then
        for f in /etc/nginx/sites-enabled/*; do
            [ -e "$f" ] || continue
            base="$(basename "$f")"
            [ "$base" = "default" ] || return 1
            grep -qF "server_name _;" "$f" 2>/dev/null || return 1
            if grep -qE "^[[:space:]]*proxy_pass[[:space:]]" "$f" 2>/dev/null; then
                return 1
            fi
        done
    fi
    if [ -d /etc/nginx/sites-available ]; then
        for f in /etc/nginx/sites-available/*; do
            [ -e "$f" ] || continue
            base="$(basename "$f")"
            case "$base" in
                default|gepa-studio) ;;
                *) return 1 ;;
            esac
        done
    fi
    return 0
}

# Наш сайт уже установлен этим скриптом ранее?
own_site_installed() {
    [ -f "$SITE_AVAIL" ] && grep -qF "$SITE_MARKER" "$SITE_AVAIL" 2>/dev/null
}

describe_running_proxies() {
    local b found=""
    for b in "${PROXY_BINS[@]}"; do
        command -v "$b" >/dev/null 2>&1 && found+=" $b($(command -v "$b"))"
    done
    for d in /etc/nginx /etc/caddy /etc/apache2 /etc/haproxy /etc/traefik /etc/lighttpd; do
        [ -d "$d" ] && found+=" ${d}"
    done
    printf '%s' "${found:-нет}"
}

# Код ответа curl с повторами (после reload nginx обычно готов сразу).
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

# Ожидание готовности ACME-челленджа через nginx после reload: ограниченное
# число повторов (15 x 1с); проверяется и HTTP-код (200), и ТЕЛО ответа
# (совпадение с ожидаемой строкой), а не только код.
wait_acme_challenge() {
    local acme_path="$1"
    local attempt code body tmp
    tmp="$(mktemp)"
    for attempt in $(seq 1 15); do
        code="$(curl -sS -o "$tmp" -w '%{http_code}' \
            -H "Host: ${DOMAIN}" "http://127.0.0.1${acme_path}" 2>/dev/null || true)"
        body="$(cat "$tmp" 2>/dev/null || true)"
        if [ "$code" = "200" ] && [ "$body" = "acme-probe-ok" ]; then
            rm -f "$tmp"
            return 0
        fi
        sleep 1
    done
    rm -f "$tmp"
    warn "ACME challenge: после 15 попыток код=${code:-нет}, последнее тело: ${body:0:80}"
    return 1
}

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

# ---------------------------------------------------------------------------
# 1. Проверки окружения (без изменений)
# ---------------------------------------------------------------------------

STAGE="проверка root"
[ "$(id -u)" -eq 0 ] || die "запускайте от root (административная консоль хостинга)"

STAGE="проверка исходных файлов"
[ -f "$SRC_SITE" ] || die "не найден конфиг сайта: $SRC_SITE"
[ -f "$SRC_SSL" ] || die "не найден TLS-snippet: $SRC_SSL"
grep -qF "$SITE_MARKER" "$SRC_SITE" || die "конфиг сайта не помечен как GEPA ($SRC_SITE)"
command -v curl >/dev/null 2>&1 || die "нужен curl"
command -v ss >/dev/null 2>&1 || die "нужен ss (iproute2)"
command -v openssl >/dev/null 2>&1 || die "нужен openssl"

STAGE="проверка службы приложения"
if ! ss -tlnH 2>/dev/null | awk -v p=":${APP_PORT}" '$4 ~ p"$" {print $4}' | grep -q "^127\.0\.0\.1:"; then
    die "приложение не слушает 127.0.0.1:${APP_PORT}: сначала поднимите gepa-studio.service (botdeploy)"
fi
if ss -tlnH 2>/dev/null | awk -v p=":${APP_PORT}" '$4 ~ p"$" {print $4}' | grep -qv "^127\.0\.0\.1:"; then
    die "порт ${APP_PORT} слушается не только на loopback — так оставлять нельзя"
fi

# ---------------------------------------------------------------------------
# 2. Read-only разведка: общие компоненты, Ермес, порты, DNS
# ---------------------------------------------------------------------------

STAGE="read-only разведка общих компонентов"

HERMES_STATE_BEFORE="$(hermes_snapshot)"
say "снимок служб Ермеса до запуска (без секретов): ${HERMES_STATE_BEFORE}"

if command -v nginx >/dev/null 2>&1; then NGINX_WAS_PRESENT=1; fi
if command -v certbot >/dev/null 2>&1; then CERTBOT_WAS_PRESENT=1; fi
if systemctl is-active --quiet nginx 2>/dev/null; then NGINX_WAS_ACTIVE=1; fi
if systemctl is-active --quiet certbot.timer 2>/dev/null; then CERTBOT_TIMER_WAS_ACTIVE=1; fi

# 2а. Прямая зависимость юнитов Ермеса от reverse proxy.
if hermes_depends_on_proxy; then
    die "обнаружена зависимость служб Ермеса от reverse proxy (nginx/др.): общий компонент не изменяю. Настройте HTTPS-маршрут для ${DOMAIN} вручную, не затрагивая Ермес"
fi

# 2б. Конфиги существующего reverse proxy упоминают Ермеса.
if proxy_configs_mention_hermes; then
    die "существующий reverse proxy обслуживает Ермес (см. признаки выше): его не изменяю и не перезагружаю. Настройте маршрут ${DOMAIN} вручную без влияния на Ермес"
fi

# 2в. Есть ли уже какие-то reverse proxy пакеты/конфиги.
EXISTING_PROXY="$(describe_running_proxies)"
if [ "$EXISTING_PROXY" != "нет" ]; then
    # Разрешены ровно два случая: наш ранее установленный сайт (идемпотентный
    # повтор) ИЛИ стоковый nginx без чужих сайтов (состояние после неудачной
    # первой установки, когда наш конфиг откатили). Всё остальное — чужой
    # proxy, его не изменяем и не перезагружаем.
    if [ "$NGINX_WAS_PRESENT" -eq 1 ] \
       && { own_site_installed || nginx_is_pristine; } \
       && ! proxy_configs_mention_hermes \
       && ! hermes_depends_on_proxy; then
        if own_site_installed; then
            say "найден nginx с ранее установленным нашим сайтом GEPA — продолжаем (идемпотентный повтор)"
        else
            say "найден nginx в стоковом состоянии (без чужих сайтов) — продолжаем (восстановление после частичной установки)"
        fi
    else
        printf '%s\n' "$EXISTING_PROXY" >&2
        die "обнаружены существующие reverse proxy компоненты (см. выше), не созданные этим скриптом. Общую службу не изменяю и не перезагружаю. Ответственный шаг: развернуть конфиг scripts/server/nginx-gepa-studio.conf вручную в вашем proxy, передавая Host \$host и X-Forwarded-Proto \$scheme на 127.0.0.1:${APP_PORT}"
    fi
fi

# 2г. Порты 80/443: никто посторонний их не слушает.
BUSY_PORTS="$(ss -tlnHp 2>/dev/null | awk '$4 ~ /:(80|443)$/ {print $0}' || true)"
if [ -n "$BUSY_PORTS" ]; then
    NON_NGINX="$(printf '%s\n' "$BUSY_PORTS" | grep -v 'users:(("nginx"' || true)"
    if [ -n "$NON_NGINX" ]; then
        printf '%s\n' "$NON_NGINX" >&2
        die "порты 80/443 заняты не nginx: остановлен шаг; разберитесь вручную"
    fi
fi

# 2д. DNS.
DNS_IP="$(getent ahostsv4 "$DOMAIN" 2>/dev/null | awk 'NR==1 { print $1 }' || true)"
A_IP="$(getent ahostsv4 "$DOMAIN" 2>/dev/null | awk '{print $1}' | sort -u | tr '\n' ' ' || true)"
say "DNS ${DOMAIN}: ${A_IP:-(не разрешается)}"
[ -n "$DNS_IP" ] || die "домен ${DOMAIN} не разрешается в IPv4 — проверьте A-запись"

# 2е. Проверка кандидатов пакетов (без установки и без apt-get update).
if [ "$NGINX_WAS_PRESENT" -eq 0 ] || [ "$CERTBOT_WAS_PRESENT" -eq 0 ]; then
    # Разбор вывода APT не зависит от локали: LC_ALL=C принудительно даёт
    # английские строки ("Candidate:", "upgraded", "newly installed").
    # Ручная правка с прода (проверка Candidate без раннего выхода grep -q,
    # из-за SIGPIPE/141 при set -o pipefail) сохранена по смыслу: вывод
    # читает awk целиком, раннего выхода из пайплайна нет.
    for pkg in nginx certbot; do
        command -v "$pkg" >/dev/null 2>&1 && continue
        CANDIDATE="$(LC_ALL=C apt-cache policy "$pkg" 2>/dev/null | awk '/Candidate:/ && !seen { print $2; seen=1 }')"
        case "$CANDIDATE" in
            ""|"(none)")
                die "у пакета ${pkg} нет кандидата в текущих индексах apt. apt-get update/upgrade скрипт не запускает — обновите индексы отдельно и повторите"
                ;;
        esac
    done
    # Симуляция установки: показываем, что и сколько будет установлено/обновлено.
    SIM="$(LC_ALL=C apt-get -s install --no-upgrade --no-install-recommends nginx certbot 2>&1 || true)"
    # Ошибки плана APT (E:) — стоп, а не разбор пустого результата.
    if printf '%s\n' "$SIM" | awk '/^E: / { bad=1 } END { exit bad ? 1 : 0 }'; then
        :
    else
        die "apt-get -s сообщил об ошибке плана установки: остановлен шаг"
    fi
    # Строка итога: "0 upgraded, 10 newly installed, 0 to remove and ...".
    PLAN="$(printf '%s\n' "$SIM" | awk '/^[0-9]+ upgraded/ && !seen { print $1, $3; seen=1 }')"
    UPGRADED="${PLAN%% *}"
    NEWCNT="${PLAN##* }"
    if [ -z "$UPGRADED" ] || [ -z "$NEWCNT" ] || [ "$UPGRADED" = "$PLAN" ]; then
        die "не удалось получить план установки пакетов (apt-get -s): остановлен шаг"
    fi
    if [ "$UPGRADED" != "0" ]; then
        die "установка потребовала бы обновить уже установленные пакеты (${UPGRADED} upgraded): общие зависимости не обновляю"
    fi
    say "план apt: новых пакетов ${NEWCNT}, обновлений 0 (--no-upgrade --no-install-recommends)"
fi

# ---------------------------------------------------------------------------
# 3. Установка пакетов (только новых; без обновлений и без перезапуска чужих)
# ---------------------------------------------------------------------------

STAGE="установка пакетов nginx/certbot"
if [ "$NGINX_WAS_PRESENT" -eq 0 ] || [ "$CERTBOT_WAS_PRESENT" -eq 0 ]; then
    export DEBIAN_FRONTEND=noninteractive
    # needrestart: только отчёт (не перезапускать службы).
    export NEEDRESTART_MODE=l
    if ! apt-get install -y -qq --no-upgrade --no-install-recommends \
            nginx certbot; then
        die "apt-get install не смог установить nginx/certbot без обновления общих пакетов"
    fi
fi
# NGINX_WAS_PRESENT / NGINX_WAS_ACTIVE / CERTBOT_TIMER_WAS_ACTIVE остаются
# снимком состояния ДО запуска: он нужен для честного отката.
say "nginx: $(nginx -v 2>&1 | sed 's/^nginx version: //') · certbot: $(certbot --version 2>&1 | head -1)"

# nginx должен пережить перезагрузку сервера: apt-установка на Ubuntu
# запускает службу, но автозагрузку не гарантирует (на практике
# is-enabled=disabled). Включаем явно; идемпотентно, без перезапуска.
if ! systemctl is-enabled --quiet nginx 2>/dev/null; then
    if systemctl enable nginx >/dev/null 2>&1; then
        say "nginx включён в автозагрузку (systemctl enable nginx)"
    else
        warn "не удалось включить nginx в автозагрузку — выполните: systemctl enable nginx"
    fi
fi

# ---------------------------------------------------------------------------
# 4. Резервная копия изменяемых файлов конфигурации
# ---------------------------------------------------------------------------

STAGE="резервная копия конфигов"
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
say "резервная копия конфигов: $BACKUP_DIR"

# ---------------------------------------------------------------------------
# 5–6. ACME: HTTP-конфиг -> проверка challenge -> сертификат
# ---------------------------------------------------------------------------

install_http_only_config() {
    local tmp
    tmp="$(mktemp)"
    cat > "$tmp" <<EOF
# ${SITE_MARKER}: временный HTTP-конфиг ТОЛЬКО для ACME-проверки.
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
    FILES_TOUCHED=1
    install -m 644 "$tmp" "$SITE_AVAIL"
    rm -f "$tmp"
    ln -sfn "../sites-available/${SITE_NAME}" "$SITE_ENABLED"
    STAGE="nginx -t (ACME-конфиг)"
    nginx -t
    if systemctl is-active --quiet nginx; then
        systemctl reload nginx
    else
        systemctl enable --now nginx >/dev/null 2>&1 || systemctl start nginx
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
    if wait_acme_challenge "/.well-known/acme-challenge/${PROBE}"; then
        say "ACME challenge отвечает: HTTP 200, содержимое верное (после reload)"
    else
        rm -f "${ACME_ROOT}/.well-known/acme-challenge/${PROBE}"
        die "ACME challenge недоступен через nginx после reload: проверьте DNS A, порт 80 и journalctl -u nginx"
    fi
    rm -f "${ACME_ROOT}/.well-known/acme-challenge/${PROBE}"

    STAGE="получение сертификата Let's Encrypt (только ${DOMAIN})"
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
CERT_PUB="$(openssl x509 -in "${CERT_DIR}/fullchain.pem" -noout -pubkey | openssl sha256)"
KEY_PUB="$(openssl pkey -in "${CERT_DIR}/privkey.pem" -pubout | openssl sha256)"
[ "$CERT_PUB" = "$KEY_PUB" ] || die "приватный ключ не соответствует сертификату"
say "TLS-файлы проверены: сертификат и ключ соответствуют, домен совпадает"

# ---------------------------------------------------------------------------
# 7. Автопродление ТОЛЬКО сертификата gepa-studio.cc.cd
# ---------------------------------------------------------------------------

STAGE="настройка автопродления"
[ -f "$RENEWAL_CONF" ] || die "нет конфигурации продления ${RENEWAL_CONF} (certbot certonly должен её создать)"
grep -qiE '^authenticator[[:space:]]*=[[:space:]]*webroot' "$RENEWAL_CONF" \
    || die "в ${RENEWAL_CONF} не указан authenticator=webroot"
grep -q "${ACME_ROOT}" "$RENEWAL_CONF" \
    || die "в ${RENEWAL_CONF} не указан webroot ${ACME_ROOT}"

mkdir -p "$(dirname "$RENEWAL_HOOK")"
HOOK_TMP="$(mktemp)"
cat > "$HOOK_TMP" <<EOF
#!/bin/sh
# Перезагрузка nginx ТОЛЬКО после обновления сертификата ${DOMAIN}.
# Прочие сертификаты (чужие renewal/hooks) этот hook не трогает: без
# совпадения RENEWED_LINEAGE/DOMAINS он молча завершается.
set -eu
DOMAIN="${DOMAIN}"
lineage="\${RENEWED_LINEAGE:-}"
case "\$lineage" in
    */live/\$DOMAIN) ;;
    *) exit 0 ;;
esac
case " \${RENEWED_DOMAINS:-} " in
    *" \$DOMAIN "*) ;;
    *) exit 0 ;;
esac
nginx -t -q
systemctl reload nginx
EOF
FILES_TOUCHED=1
install -m 755 "$HOOK_TMP" "$RENEWAL_HOOK"
rm -f "$HOOK_TMP"

if ! systemctl is-enabled --quiet certbot.timer 2>/dev/null; then
    systemctl enable --now certbot.timer >/dev/null 2>&1 || true
fi
if systemctl is-active --quiet certbot.timer; then
    say "certbot.timer активен"
else
    warn "certbot.timer не активен — проверьте автопродление: systemctl status certbot.timer"
fi

STAGE="проверка deploy-hook (только для ${DOMAIN})"
sh -n "$RENEWAL_HOOK"
# 1) чужой сертификат: hook должен молча ничего не делать;
RENEWED_LINEAGE="/etc/letsencrypt/live/other.example.com" \
RENEWED_DOMAINS="other.example.com" "$RENEWAL_HOOK"
# 2) наш сертификат: hook проверяет конфиг и перезагружает nginx.
RENEWED_LINEAGE="$CERT_DIR" RENEWED_DOMAINS="$DOMAIN" "$RENEWAL_HOOK"

if certbot renew --help 2>&1 | grep -q -- '--cert-name'; then
    STAGE="проверка renew --dry-run (только ${DOMAIN})"
    if ! certbot renew --dry-run --quiet --non-interactive --no-random-sleep-on-renew \
            --cert-name "$DOMAIN"; then
        die "certbot renew --dry-run для ${DOMAIN} завершился с ошибкой: автопродление не проверено"
    fi
    say "автопродление проверено: renewal-конфиг webroot, hook только для ${DOMAIN}, renew --dry-run (только ${DOMAIN}) OK"
else
    die "certbot не поддерживает ограничение renew одним сертификатом (--cert-name): общий renew не запускаю"
fi

# ---------------------------------------------------------------------------
# 8. Полный HTTPS-конфиг
# ---------------------------------------------------------------------------

STAGE="установка TLS-snippet"
mkdir -p "$(dirname "$SSL_SNIPPET")"
FILES_TOUCHED=1
install -m 644 "$SRC_SSL" "$SSL_SNIPPET"

STAGE="установка HTTPS-конфига сайта"
FILES_TOUCHED=1
install -m 644 "$SRC_SITE" "$SITE_AVAIL"
ln -sfn "../sites-available/${SITE_NAME}" "$SITE_ENABLED"

STAGE="nginx -t (HTTPS-конфиг)"
for f in "${CERT_DIR}/fullchain.pem" "${CERT_DIR}/privkey.pem" "$SSL_SNIPPET" "$ACME_ROOT"; do
    [ -e "$f" ] || die "отсутствует файл, на который ссылается конфиг: $f"
done
nginx -t

STAGE="перезагрузка nginx"
systemctl reload nginx

# ---------------------------------------------------------------------------
# 9. Проверки результата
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

LISTEN_8765="$(ss -tlnH 2>/dev/null | awk -v p=":${APP_PORT}" '$4 ~ p"$" {print $4}' || true)"
if echo "$LISTEN_8765" | grep -qvE '^127\.0\.0\.1:' ; then
    die "порт ${APP_PORT} слушает не только loopback: ${LISTEN_8765}"
fi
say "порт ${APP_PORT} по-прежнему только на loopback"

# Службы Ермеса не должны были измениться: сверяем снимок состояния.
HERMES_STATE_AFTER="$(hermes_snapshot)"
if [ "$HERMES_STATE_BEFORE" != "$HERMES_STATE_AFTER" ]; then
    warn "состояние служб Ермеса отличается от снимка до запуска!"
    warn "  было:  ${HERMES_STATE_BEFORE}"
    warn "  стало: ${HERMES_STATE_AFTER}"
    warn "Скрипт не запускал и не перезапускал службы Ермеса; проверьте причину смены состояния вручную."
else
    say "службы Ермеса не изменились (снимок состояния совпадает): ${HERMES_STATE_AFTER}"
fi

say "ГОТОВО: https://${DOMAIN}/ открыт, авторизация обязательна."
say "Изменены только файлы GEPA: ${SITE_AVAIL}, ${SITE_ENABLED}, ${SSL_SNIPPET}, ${RENEWAL_HOOK}, ${RENEWAL_CONF}, ${CERT_DIR}"
say "Резервная копия файлов конфигурации до запуска: ${BACKUP_DIR}"
say "Откат ФАЙЛОВ: tar -xzf ${BACKUP_DIR}/files.tar.gz -C / (и systemctl reload nginx)."
say "Если пакеты nginx/certbot были установлены впервые — они остаются в системе; удалить вручную: apt-get remove nginx nginx-common certbot"
