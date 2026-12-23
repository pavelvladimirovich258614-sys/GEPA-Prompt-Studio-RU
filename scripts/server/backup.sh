#!/usr/bin/env bash
# Резервная копия данных закрытого экземпляра GEPA-Prompt-Studio-RU.
#
# Копируется весь каталог данных (studio.db, models.json, connections,
# зашифрованное хранилище секретов и ключ шифрования). Каталог бэкапов
# создаётся с правами 0700, архивы — 0600. Секреты не печатаются.
#
# Использование: scripts/server/backup.sh [метка]
# Код возврата 0 — копия создана.
set -euo pipefail

DATA_DIR="${GEPA_DATA_DIR:-$HOME/gepa-studio-data}"
BACKUP_DIR="${GEPA_BACKUP_DIR:-$HOME/gepa-studio-backups}"
LABEL="${1:-manual}"
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"

if [ ! -d "$DATA_DIR" ]; then
    echo "FAIL: каталог данных не найден: $DATA_DIR" >&2
    exit 1
fi
umask 077
mkdir -p "$BACKUP_DIR"
chmod 700 "$BACKUP_DIR" 2>/dev/null || true

TARGET="${BACKUP_DIR}/gepa-data-${STAMP}-${LABEL}.tar.gz"
# SQLite в режиме WAL: сначала аккуратно сохраняем согласованный снимок
# через sqlite3, если он установлен; иначе копируем файлы как есть (сервис
# на время копирования не останавливается — для холодной копии используйте
# rollback/остановку).
SNAPSHOT="$(mktemp -d "${TMPDIR:-/tmp}/gepa-backup-XXXXXX")"
trap 'rm -rf "$SNAPSHOT"' EXIT
cp -a "$DATA_DIR/." "$SNAPSHOT/"
if command -v sqlite3 >/dev/null 2>&1 && [ -f "$DATA_DIR/studio.db" ]; then
    rm -f "$SNAPSHOT/studio.db-wal" "$SNAPSHOT/studio.db-shm"
    sqlite3 "$DATA_DIR/studio.db" ".backup '${SNAPSHOT}/studio.db'" 2>/dev/null || true
fi
tar -C "$SNAPSHOT" -czf "$TARGET" .
chmod 600 "$TARGET"
echo "бэкап создан: $TARGET ($(du -h "$TARGET" | cut -f1))"
# Храним последние 20 архивов, старые удаляем (это наши собственные копии).
ls -1t "${BACKUP_DIR}"/gepa-data-*.tar.gz 2>/dev/null | tail -n +21 | while read -r old; do
    rm -f -- "$old"
done
