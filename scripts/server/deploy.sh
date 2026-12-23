#!/usr/bin/env bash
# Установка/обновление закрытого экземпляра GEPA-Prompt-Studio-RU на сервере.
#
# Запуск ТОЛЬКО от пользователя botdeploy (без root). Идемпотентно:
# первичная установка и обновление одним скриптом. Layout:
#
#   ~/gepa-studio/app        код (git checkout закреплённого коммита)
#   ~/gepa-studio/venv       venv (python3 -m venv --system-site-packages)
#   ~/gepa-studio/env        (0600) переменные окружения сервиса
#   ~/gepa-studio-data/      (0700) данные: studio.db, models.json, соединения,
#                            зашифрованное хранилище секретов и ключ
#   ~/gepa-studio-backups/   (0700) резервные копии данных
#
# Использование (из каталога ~/gepa-studio/app):
#   bash scripts/server/deploy.sh [git-ref]
# git-ref по умолчанию — origin/main (свежий опубликованный коммит).
#
# Сервис запускается с --enable-live: облачный режим доступен только
# авторизованному владельцу; сетевые запросы к моделям — только по явному
# действию в интерфейсе (кнопки/генерация/запуск), бюджеты и подтверждение
# плана сохраняются.
# Публичный HTTPS снаружи настраивает reverse proxy (см. docs/SERVER_DEPLOY.md,
# нужен root на отдельном шаге).
set -euo pipefail

REF="${1:-origin/main}"
DOMAIN="${GEPA_DOMAIN:-gepa-studio.cc.cd}"
PORT="${GEPA_PORT:-8765}"
BASE="$HOME/gepa-studio"
APP="$BASE/app"
VENV="$BASE/venv"
ENV_FILE="$BASE/env"
DATA_DIR="$HOME/gepa-studio-data"
BACKUP_DIR="$HOME/gepa-studio-backups"
UNIT_DIR="$HOME/.config/systemd/user"
SERVICE="gepa-studio.service"

say() { printf '== %s\n' "$*"; }
die() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || die "запускать от пользователя botdeploy, не от root"
[ -d "$APP/.git" ] || die "нет репозитория $APP (сначала: git clone <repo> $APP)"
cd "$APP"
[ "$(pwd -P)" = "$(cd "$APP" && pwd -P)" ] || die "работаем из $APP"

WAS_ACTIVE=0
if systemctl --user is-active --quiet "$SERVICE" 2>/dev/null; then
    WAS_ACTIVE=1
fi
BEFORE_SHA="$(git rev-parse HEAD 2>/dev/null || true)"

say "1/7 Получаем код: $REF"
git fetch --quiet origin
if [ "$REF" = "origin/main" ]; then
    git checkout --quiet -B main origin/main
else
    git checkout --quiet --detach "$REF"
fi
NEW_SHA="$(git rev-parse HEAD)"
say "    HEAD: $NEW_SHA"

say "2/7 Виртуальное окружение"
if [ ! -x "$VENV/bin/python" ]; then
    python3 -m venv --system-site-packages "$VENV"
fi
"$VENV/bin/python" -m pip install --quiet --disable-pip-version-check -e .
"$VENV/bin/python" -c "import gepa_studio, cryptography; print('    gepa_studio', gepa_studio.__version__, '· cryptography', cryptography.__version__)"

say "3/7 Каталоги данных и права"
umask 077
mkdir -p "$DATA_DIR" "$BACKUP_DIR"
chmod 700 "$DATA_DIR" "$BACKUP_DIR"

say "4/7 Конфигурация окружения ($ENV_FILE)"
FIRST_INSTALL=0
if [ ! -f "$ENV_FILE" ]; then
    FIRST_INSTALL=1
    "$VENV/bin/python" - "$ENV_FILE" "$DATA_DIR" <<'PYEOF'
import secrets, sys
from pathlib import Path
from gepa_studio.app.auth import hash_password

env_path, data_dir = Path(sys.argv[1]), sys.argv[2]
password = secrets.token_urlsafe(18)
content = "\n".join([
    "GEPA_STUDIO_AUTH_USER=owner",
    f"GEPA_STUDIO_AUTH_PASSWORD_HASH={hash_password(password)}",
    f"GEPA_STUDIO_SESSION_SECRET={secrets.token_urlsafe(48)}",
    f"GEPA_STUDIO_SECRET_KEY_FILE={data_dir}/secrets.key",
    "",
])
with env_path.open("w", encoding="utf-8") as fh:
    fh.write(content)
env_path.chmod(0o600)
pw_path = env_path.parent / "initial-password.txt"
with pw_path.open("w", encoding="utf-8") as fh:
    fh.write(password + "\n")
pw_path.chmod(0o600)
print("    созданы env и initial-password.txt (пароль владельцу — только в файле)")
PYEOF
else
    chmod 600 "$ENV_FILE"
    say "    существующий env сохранён без изменений"
fi

say "5/7 Резервная копия данных перед переключением"
if [ -n "$(ls -A "$DATA_DIR" 2>/dev/null)" ]; then
    bash scripts/server/backup.sh "deploy-${NEW_SHA:0:8}"
fi

say "6/7 Юнит systemd (user) и перезапуск"
mkdir -p "$UNIT_DIR"
install -m 644 scripts/server/gepa-studio.service "$UNIT_DIR/$SERVICE"
systemctl --user daemon-reload
systemctl --user enable "$SERVICE" >/dev/null 2>&1 || true
systemctl --user restart "$SERVICE"

# Ждём готовности uvicorn (импорт приложения занимает пару секунд; сразу
# после restart порт ещё не открыт).
for _i in $(seq 1 60); do
    if curl -s -o /dev/null "http://127.0.0.1:${PORT}/login"; then break; fi
    sleep 1
done
say "7/7 Проверка живого экземпляра"
GEPA_PORT="$PORT" bash scripts/server/healthcheck.sh

# Точку отката фиксируем только ПОСЛЕ успешной проверки.
if [ "$WAS_ACTIVE" -eq 1 ] && [ -n "$BEFORE_SHA" ] && [ "$BEFORE_SHA" != "$NEW_SHA" ]; then
    echo "$BEFORE_SHA" > "$BASE/previous_release"
fi
echo "$NEW_SHA" > "$BASE/current_release"

say "Готово: развёрнут коммит $NEW_SHA на 127.0.0.1:${PORT}"
say "Облачный режим включён (--enable-live): сетевые запросы к моделям выполняются только по явному действию владельца в интерфейсе."
if [ "$FIRST_INSTALL" -eq 1 ]; then
    say "Первичный вход: пользователь owner, пароль — в ~/gepa-studio/initial-password.txt"
    say "После первого входа смените пароль (команды — в docs/SERVER_DEPLOY.md)."
fi
