#!/usr/bin/env bash
set +x
set -euo pipefail
umask 077
source "$(dirname "$0")/common.sh"

[[ $# == 1 && $1 == /* && -d $1 ]] || fail 'Использование: restore.sh /полный/путь/к/копии'
[[ ${MEDIA_ROOT:-} == /* && $MEDIA_ROOT != / ]] || fail 'Явно задайте абсолютный путь MEDIA_ROOT для восстановления.'
check_database
case "$DB_NAME" in
    postgres|template0|template1) fail 'Укажите отдельную целевую базу.' ;;
esac
backup=$(cd -P -- "$1" && pwd -P)
media=${MEDIA_ROOT%/}
shopt -s dotglob nullglob
check_media() {
    [[ ! -L $media ]] || fail 'MEDIA_ROOT не должен быть ссылкой.'
    if [[ -e $media ]]; then
        [[ -d $media && -r $media && -x $media && -w $media ]] || fail 'MEDIA_ROOT недоступен.'
        local entries=("$media"/*)
        [[ ${#entries[@]} == 0 ]] || fail 'Каталог MEDIA_ROOT не пуст.'
    fi
}
check_media
for name in database.dump media.tar.gz SHA256SUMS; do
    [[ -f $backup/$name && ! -L $backup/$name ]] || fail "Отсутствует обычный файл $name."
done
(cd "$backup" && checksums | cmp -s - SHA256SUMS) || fail 'Контрольные суммы не совпадают.'
pg_restore --list "$backup/database.dump" >/dev/null
check_archive "$backup/media.tar.gz"

# Пустой считается новая база без объектов в public, сторонних схем,
# дополнительных расширений и больших объектов. Все ошибки прерывают запуск.
empty=$(psql --no-password -XAt --set=ON_ERROR_STOP=1 --dbname="$DB_NAME" <<'SQL'
SELECT NOT EXISTS (
    SELECT 1 FROM pg_namespace
        WHERE nspname NOT IN ('pg_catalog', 'information_schema', 'public') AND nspname !~ '^pg_(toast|temp_)'
    UNION ALL SELECT 1 FROM pg_depend
        WHERE refclassid = 'pg_namespace'::regclass AND refobjid = 'public'::regnamespace
    UNION ALL SELECT 1 FROM pg_class WHERE relnamespace = 'public'::regnamespace
    UNION ALL SELECT 1 FROM pg_extension WHERE extname <> 'plpgsql'
    UNION ALL SELECT 1 FROM pg_largeobject_metadata
    UNION ALL SELECT 1 FROM pg_foreign_server
    UNION ALL SELECT 1 FROM pg_event_trigger
    UNION ALL SELECT 1 FROM pg_publication
);
SQL
)
[[ $empty == t ]] || fail 'База не пуста. Создайте отдельную пустую базу.'

# Сначала распаковываем в закрытый соседний каталог. Ошибка чтения архива
# или нехватка места не должны приводить к частичному восстановлению БД.
mkdir -p -- "$media"
check_media
stage=$(mktemp -d "$(dirname "$media")/.maze-restore.XXXXXXXX")
trap 'if [[ -d $stage ]]; then printf "Временные файлы восстановления: %s\n" "$stage" >&2; fi' EXIT
tar --no-same-owner --no-same-permissions -xzkf "$backup/media.tar.gz" -C "$stage"
check_media
pg_restore --no-password --single-transaction --exit-on-error --no-owner --no-acl \
    --dbname="$DB_NAME" "$backup/database.dump"
check_media
for entry in "$stage"/*; do
    mv -n -- "$entry" "$media/"
    [[ ! -e $entry ]] || fail 'Публикация media прервана. Сохраните временные файлы.'
done
rmdir -- "$stage"
printf 'Восстановлено в базу %s и каталог %s\n' "$DB_NAME" "$media"
