# Автозапуск начислений через systemd

Пример службы запускает `manage.py sync_solutions --watch` при загрузке сервера. Если процесс завершится, systemd запустит его снова через 30 секунд. Для одной базы достаточно одного такого процесса.

Перед установкой примените миграции Django и замените в примере пользователя `maze`, путь к каталогу с `manage.py` и путь к Python виртуального окружения на свои.

Службе нужны та же база PostgreSQL и те же настройки Django, что и веб-приложению. `config/settings.py` читает `.env` рядом с `manage.py`. Проверьте, что пользователь службы может прочитать файл с `JWT_SIGNING_KEY` и настройками `DB_NAME`, `DB_USER`, `DB_PASSWORD`, `DB_HOST`, `DB_PORT`. Если веб-служба получает их через `EnvironmentFile`, укажите тот же файл в секции `[Service]`. Не добавляйте значения секретов в файл службы и в Git.

Выполните из каталога с `manage.py` на сервере с systemd.

```sh
sudo install -m 0644 docs/systemd/crocodile-maze-rewards.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now crocodile-maze-rewards.service
```

После перезагрузки проверьте автозапуск, состояние процесса и журнал текущей загрузки.

```sh
sudo systemctl is-enabled crocodile-maze-rewards.service
sudo systemctl status crocodile-maze-rewards.service --no-pager
sudo journalctl -u crocodile-maze-rewards.service -b -n 50 --no-pager
```

При наличии пропусков в журнале появятся дата расчёта и размер очереди. Если все начисления выполнены, обработчик ждёт полуночи. Логику восстановления пропущенных дней описывает [порядок начислений](../solutions.md).

После обновления кода или окружения выполните `sudo systemctl restart crocodile-maze-rewards.service`. Если меняли файл службы, перед перезапуском обновите его копию в `/etc/systemd/system/` и повторите `sudo systemctl daemon-reload`.
