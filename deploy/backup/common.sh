# Общие проверки backup.sh и restore.sh. Содержимое .env не выполняем.
fail() {
    printf 'Ошибка: %s\n' "$*" >&2
    exit 1
}

check_database() {
    # Не передаём libpq строку подключения вместо имени базы. Восстановление
    # должно использовать тот же сервер и базу, что и предварительная проверка.
    [[ ${DB_NAME:-} =~ ^[[:alnum:]_][[:alnum:]_.-]*$ ]] || fail 'Задайте DB_NAME обычным именем базы.'
    unset PGHOSTADDR PGSERVICE PGSERVICEFILE PGOPTIONS
    export PGHOST="${DB_HOST:-}" PGPORT="${DB_PORT:-5432}" PGUSER="${DB_USER:-$(id -un)}"
    if [[ -n ${DB_PASSWORD:-} ]]; then
        export PGPASSWORD="$DB_PASSWORD"
    fi
    unset DB_PASSWORD
}

checksums() {
    if command -v sha256sum >/dev/null; then
        sha256sum database.dump media.tar.gz
    else
        shasum -a 256 database.dump media.tar.gz
    fi
}

check_archive() {
    # В media хранятся только каталоги и обычные файлы. Ссылки не переносим.
    LC_ALL=C tar -tzvf "$1" | awk 'substr($0, 1, 1) !~ /^[-d]$/ { bad = 1 } END { exit bad }' ||
        fail 'Архив media повреждён или содержит ссылки либо специальные файлы.'
}
