#!/usr/bin/env bash
# Проверка живого экземпляра GEPA-Prompt-Studio-RU на сервере (без root).
#
# Проверяет, что процесс слушает ТОЛЬКО loopback и что закрытые страницы
# требуют вход. Секреты не печатает. Код возврата 0 — всё в порядке.
set -euo pipefail

PORT="${GEPA_PORT:-8765}"
BASE="http://127.0.0.1:${PORT}"
FAIL=0

say() { printf '%s\n' "$*"; }
bad() { printf 'FAIL: %s\n' "$*" >&2; FAIL=1; }

# 1. Слушает ли сервис вообще (и только ли на loopback).
LISTEN="$(ss -tln 2>/dev/null | awk -v p=":${PORT}" '$4 ~ p"$" {print $4}' || true)"
if [ -z "$LISTEN" ]; then
    bad "порт ${PORT} никто не слушает"
else
    say "слушает: ${LISTEN}"
    echo "$LISTEN" | grep -qvE '^(127\.0\.0\.1|\[::1\]):' && bad "порт доступен не только на loopback: ${LISTEN}"
fi

# 2. Страница входа доступна без авторизации.
LOGIN_CODE="$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/login" || true)"
[ "$LOGIN_CODE" = "200" ] && say "/login -> 200" || bad "/login -> ${LOGIN_CODE}"

# 3. Закрытый API требует вход (401 без cookie).
API_CODE="$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/api/state" || true)"
[ "$API_CODE" = "401" ] && say "/api/state без входа -> 401" || bad "/api/state без входа -> ${API_CODE} (ожидалось 401)"

# 4. Главная страница уводит на вход.
ROOT_CODE="$(curl -s -o /dev/null -w '%{http_code}' "${BASE}/" || true)"
[ "$ROOT_CODE" = "302" ] || [ "$ROOT_CODE" = "307" ] && say "/ без входа -> ${ROOT_CODE} (редирект на /login)" || bad "/ без входа -> ${ROOT_CODE}"

# 5. Юнит активен.
if systemctl --user is-active --quiet gepa-studio.service; then
    say "gepa-studio.service: active"
else
    bad "gepa-studio.service не активен"
fi

if [ "$FAIL" -ne 0 ]; then
    exit 1
fi
say "healthcheck: OK"
