# Первый запуск Crocodile Maze

Архив содержит готовый фронтенд, код сервера, миграции, 52 рисунка каталога, скрипты и образцы служб. В комплекте нет базы, учётных данных, локального файла настроек, медиа игроков и тестовых карт. Исходные коммиты записаны в `VERSIONS`. Время игры фиксировано на UTC+4.

## Что создаётся в базе

1. Миграции создают таблицы, служебные права и роли, закреплённый пост с правилами. Пользователей ещё нет.
2. Команда `init_release` просит в терминале логин, необязательный адрес почты и пароль первого администратора. Используйте свой хендл без знака @. Пароль не нужен при сборке, в чате и в файле настроек. У первого администратора будет личный аватар.
3. По умолчанию загружаются 15 предметов снаряжения, 19 заклинаний и 18 противников. Чтобы сначала оставить каталог пустым, используйте `init_release --without-catalog`. Для установки шаблонов позднее есть `seed_catalog`.
4. Группы, ученики, балансы, прохождения и карты создаются на сервере отдельно. Публичная регистрация создаёт гостя с заявкой. Не открывайте регистрацию до создания собственного аккаунта.

## Условия

Пример рассчитан на отдельный Linux-сервер с systemd, Python 3.12 или 3.13, PostgreSQL 16, Caddy 2 и локальной аутентификацией PostgreSQL через Unix-сокет по пользователю ОС. Для проверки использовался Python 3.13. Node.js на сервере не нужен. Записи DNS для выбранного домена должны вести на сервер, входящие TCP-порты 80 и 443 должны быть доступны. Gunicorn слушает только 127.0.0.1. База и порт Gunicorn не должны быть доступны из интернета.

Дальше приведены команды для **новой установки** в пустой каталог. На сервере с действующим сайтом сохраните его конфигурацию и подключите отдельный блок Caddy через `import`. Команды выполняются в одной оболочке. Замените домен и путь к архиву на свои. Сохраните рядом файл с контрольной суммой.

```bash
DOMAIN=maze.example.org
ARCHIVE=crocodile-maze.tar.gz
sha256sum -c "$ARCHIVE.sha256"
sudo install -d -m 755 /srv/maze
sudo tar --no-same-owner -xzf "$ARCHIVE" -C /srv/maze
cd /srv/maze/backend
```

Установите пакеты Python с модулем venv, PostgreSQL с клиентскими утилитами и Caddy. Например, на чистой Ubuntu 24.04 после настройки репозиториев и обновления системы можно использовать команды ниже. Убедитесь, что доступны `python3 --version`, `pg_dump --version`, `caddy version`. Для проверки конфигурации использовался Caddy 2.10.2.

```bash
sudo apt-get update
sudo apt-get install python3-venv postgresql postgresql-client caddy
sudo systemctl enable --now postgresql
sudo useradd --system --home-dir /var/lib/maze --shell /usr/sbin/nologin maze
sudo install -d -o maze -g maze -m 700 /var/lib/maze /var/lib/maze/media /var/lib/maze/static /var/backups/maze
sudo install -d -o root -g maze -m 750 /etc/maze
sudo -u postgres createuser --no-createdb --no-createrole --no-superuser maze
sudo -u postgres createdb -O maze -T template0 --encoding=UTF8 --locale=C.UTF-8 maze
sudo python3 -m venv .venv
sudo .venv/bin/python -m pip install -r deploy/requirements.txt
sudo .venv/bin/python -m pip check
sudo .venv/bin/python deploy/configure.py "$DOMAIN"
sudo chown root:maze /etc/maze/maze.env
sudo chmod 640 /etc/maze/maze.env
```

Конфигуратор создаёт два разных случайных ключа и отказывается перезаписывать файлы. Сохраните `/etc/maze/maze.env` отдельно в защищённом месте. При другой схеме размещения PostgreSQL измените параметры `DB_*` до миграций. Автоматический обработчик Codeforces в веб-процессах выключен, его запускает отдельная служба вместе с API.

## Проверка и первая миграция

```bash
sudo -u maze ./deploy/manage check --deploy --database default
sudo -u maze ./deploy/manage migrate --noinput
sudo -u maze ./deploy/manage init_release
sudo -u maze ./deploy/manage migrate --check
```

Если проверка возвращает `maze.E002`, остановитесь до миграций. Проверьте `SELECT lower('ЯЁ'), upper('тест');` в новой базе. Должно получиться `яё` и `ТЕСТ`. Нужна поддержка регистра кириллицы для поиска и проверки уникальности. С локалью `C` проверка на репетиции не прошла.

Для первого запуска HSTS задан на час для домена игры. Предупреждения Django `security.W005` и `security.W021` ожидаемы. Не включайте наследование поддоменами и preload без проверки всей зоны. Остальные предупреждения разберите до публикации. [Рекомендации Django по HSTS](https://docs.djangoproject.com/en/6.0/ref/middleware/#http-strict-transport-security).

## Запуск

```bash
sudo install -m 644 deploy/systemd/maze*.service deploy/backup/maze-backup.service deploy/backup/maze-backup.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now maze.service maze-backup.timer
sudo systemctl status maze.service maze-rewards.service maze-backup.timer --no-pager
sudo systemctl start maze-backup.service
sudo journalctl -u maze-backup.service -n 10 --no-pager
sudo install -m 644 /etc/maze/Caddyfile /etc/caddy/maze.caddy
```

Добавьте в `/etc/caddy/Caddyfile` отдельной строкой вне других блоков `import /etc/caddy/maze.caddy`. Если уже настроен импорт всех файлов этого каталога, второй раз добавлять его не нужно. Сохраните действующие блоки других сайтов. Проверьте, что нет второго блока для того же домена.

```bash
sudo caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
sudo systemctl enable --now caddy
sudo systemctl reload caddy
python3 deploy/smoke.py "$DOMAIN"
```

Сценарий проверяет сертификат, фронтенд, прямой вход в рюкзак, доступность API и БД, запрет доступа к служебным адресам, вход без токена и CSRF cookie. Сеанс пользователя при этом не создаётся. Если Caddy ещё получает сертификат, проверьте его журнал. Публичное приложение администратора доступно через обычный вход в игру. Django Admin, документация API и каталог media наружу не выдаются.

## До приглашения учеников

- Войдите своим логином. Проверьте, что пользователь один, роли доступны, опубликованы правила, а на страницах групп и карт пусто. Создайте первую карту, группу и назначение.
- Проверьте заявку отдельного тестового пользователя, вручную сверьте хендл Codeforces и подтвердите роль. Проверьте игру на телефоне. Решите, какие тестовые учётные записи нужны на сервере.
- В первую ночь сравните решения за вчера с шагами и баллами. Для проверки перезапуска посмотрите `sudo journalctl -u maze-rewards.service --since yesterday`. После рестарта не должно быть повторных начислений. Не запускайте параллельно старую службу начислений.
- Направьте мониторинг на `/api/ready/`. HTTP 503 означает проблему с подключением к БД или отсутствие активного администратора. `/api/health/` проверяет только веб-приложение. Контролируйте место на диске и ошибки резервирования.
- В 02:15 по игровому времени запускается резервное копирование. Переносите готовые копии на отдельное хранилище и периодически проверяйте восстановление. [Ограничения и порядок восстановления](backup/README.md).
- Команда `sudo -u maze ./deploy/manage pilot_balance` показывает суточный отчёт по боям и предметам. [Параметры отчёта](../docs/pilot-balance.md).

## Обновление и откат

Перед обновлением остановите запись в игру, сохраните текущую версию кода и запустите `sudo systemctl start maze-backup.service`. Проверьте успешное завершение. Разверните код и фронтенд из одного архива, обновите зависимости, примените миграции и перезапустите `maze.service`. Повторно проверьте `smoke.py`. При обновлении не запускайте `init_release` или `configure.py` и не заменяйте окружение из резервной копии разработки. При несовместимых миграциях для отката восстанавливайте БД и media в новые пустые цели вместе с предыдущим кодом.

## Сборка из исходников

Из чистой рабочей копии бэкенда с Python 3.13 и Node.js 22.22 выполните `python3 deploy/package.py ../maze-frontend ../crocodile-maze.tar.gz`. Нужен отсутствующий выходной файл. Сборка берёт только закоммиченные версии и запускает проверку типов, линтер, тесты и сборку интерфейса. Для серверных тестов используйте отдельную БД PostgreSQL с правом создавать тестовую базу и подходящей локалью в шаблоне. В установленный архив тесты и исходники интерфейса не входят.
