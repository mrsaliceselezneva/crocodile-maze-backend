#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
source "$(dirname "$0")/common.sh"

[[ $# == 0 ]] || fail 'Запустите backup.sh без аргументов.'
check_database
media=${MEDIA_ROOT:-/var/lib/maze/media}
backups=${BACKUP_DIR:-/var/backups/maze}
[[ $media == /* && -d $media && -r $media && -x $media ]] || fail 'Нужен доступный каталог MEDIA_ROOT с абсолютным путём.'
[[ $backups == /* ]] || fail 'Укажите абсолютный путь BACKUP_DIR.'
media=$(cd -P -- "$media" && pwd -P)
mkdir -p -- "$backups"
backups=$(cd -P -- "$backups" && pwd -P)
[[ $media != / && "$backups/" != "$media/"* ]] || fail 'Копии нельзя хранить внутри MEDIA_ROOT.'

# Только полностью подготовленная копия получает окончательное имя.
work=$(mktemp -d "$backups/.incomplete.XXXXXXXX")
trap 'if [[ -d $work ]]; then printf "Незавершённая копия: %s\n" "$work" >&2; fi' EXIT
pg_dump --no-password --format=custom --no-owner --no-acl --dbname="$DB_NAME" --file="$work/database.dump"
pg_restore --list "$work/database.dump" >/dev/null
COPYFILE_DISABLE=1 tar -czf "$work/media.tar.gz" -C "$media" .
check_archive "$work/media.tar.gz"
(cd "$work" && checksums > SHA256SUMS)
dest="$backups/maze-$(date -u +%Y%m%dT%H%M%SZ)-${work##*.}"
[[ ! -e $dest && ! -L $dest ]] || fail 'Имя копии уже занято.'
mv -- "$work" "$dest"
printf '%s\n' "$dest"
