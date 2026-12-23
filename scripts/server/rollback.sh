#!/usr/bin/env bash
# Откат закрытого экземпляра GEPA-Prompt-Studio-RU на предыдущий релиз.
#
# Что делает:
#   1. берёт ссылку на предыдущий релиз из ~/gepa-studio/previous_release
#      (или из аргумента: scripts/server/rollback.sh <git-ref>);
#   2. делает резервную копию данных ДО отката;
#   3. переключает код на указанный коммит, перезапускает службу,
#      проверяет живой экземпляр.
#
# Данные (~/gepa-studio-data) откат НЕ трогает: они переживают смену
# релиза. Восстановление данных из архива — отдельное явное действие
# (см. docs/SERVER_DEPLOY.md, раздел «Откат и восстановление»).
set -euo pipefail

BASE="$HOME/gepa-studio"
APP="$BASE/app"
SERVICE="gepa-studio.service"
PORT="${GEPA_PORT:-8765}"
REF="${1:-}"

say() { printf '== %s\n' "$*"; }
die() { printf 'FAIL: %s\n' "$*" >&2; exit 1; }

[ "$(id -u)" -ne 0 ] || die "запускать от пользователя botdeploy"
[ -d "$APP/.git" ] || die "нет репозитория $APP"
cd "$APP"

if [ -z "$REF" ]; then
    REF="$(cat "$BASE/previous_release" 2>/dev/null || true)"
    [ -n "$REF" ] || REF="HEAD~1"
fi
CURRENT="$(git rev-parse HEAD)"
TARGET="$(git rev-parse "$REF")" || die "неизвестный коммит для отката: $REF"
if [ "$CURRENT" = "$TARGET" ]; then
    die "уже на коммите $TARGET — откатываться некуда"
fi

say "Откат: $CURRENT -> $TARGET"
say "Резервная копия данных перед откатом"
bash scripts/server/backup.sh "prerollback"

say "Переключение кода и перезапуск"
git checkout --quiet --detach "$TARGET"
[ -f "$BASE/venv/bin/python" ] || die "venv не найден: обновите окружение вручную (deploy.sh)"
"$BASE/venv/bin/python" -m pip install --quiet --disable-pip-version-check -e .
systemctl --user daemon-reload
systemctl --user restart "$SERVICE"

# Ждём готовности uvicorn (импорт приложения занимает пару секунд; сразу
# после restart порт ещё не открыт).
for _i in $(seq 1 60); do
    if curl -s -o /dev/null "http://127.0.0.1:${PORT}/login"; then break; fi
    sleep 1
done
say "Проверка живого экземпляра"
GEPA_PORT="$PORT" bash scripts/server/healthcheck.sh
say "Откат выполнен на $TARGET. Вернуть предыдущий: git checkout $CURRENT && systemctl --user restart $SERVICE"
