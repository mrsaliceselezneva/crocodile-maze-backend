# Автопубликация Crocodile Maze

Для обычной публикации достаточно пуша в `main`. [Условия выкладки и отката](../README.md#автоматическое-обновление-и-откат) действуют на обе части игры. Доступ на запись в `main` даёт возможность менять код приложения с доступом к данным игроков. Ограничьте его доверенными участниками.

## Установка на новый сервер

Сначала завершите [первый запуск](../README.md). Эта конфигурация рассчитана на Ubuntu 24.04 x86_64, systemd, git, bash, curl, tar, xz, Python 3.12 с venv, публичные репозитории и HTTPS на `crcdlmaze.duckdns.org`. Каталоги `/srv/maze` и `/srv/maze-releases` должны находиться на одном разделе. Для смены адреса обновите также DOMAIN в publish.py и SITE в обоих production.yml.

Из проверенной рабочей копии бэкенда выполните следующие команды. Служба берёт код управления только из каталога root. При изменении самой службы повторите установку после проверки изменений. Новые версии игры никогда не заменяют эти файлы и системные службы.

```bash
python3 -m unittest discover -s deploy/auto -p 'test_*.py'
sudo install -d -m 0700 /root/maze-deploy-stage
sudo install -m 0644 deploy/auto/{build,install,prepare}.sh deploy/auto/{publish,github_gate}.py \
  deploy/auto/maze-deploy.{service,timer} deploy/smoke.py /root/maze-deploy-stage/
sudo bash /root/maze-deploy-stage/install.sh
```

Установщик проверяет SHA-256 дистрибутива Node.js, создаёт пользователя для сборки и проверяет доступность игры до и после первого переключения. Исходная установка остаётся в `/srv/maze-releases/bootstrap`. Сервер хранит каталоги активных компонентов и четыре последних каталога сборок. Секреты, медиа, резервные копии и база находятся отдельно. Сборка использует публичные HTTPS-адреса без токенов, отдельный каталог и лимит 900 МБ памяти.

## Диагностика

```bash
systemctl list-timers maze-deploy.timer
sudo journalctl -u maze-deploy.service -n 80 --no-pager
sudo journalctl -u maze.service -u maze-rewards.service -u maze-backup.service -n 40 --no-pager
cat /srv/maze/VERSIONS
curl -fsS https://crcdlmaze.duckdns.org/release.json
curl -fsS https://crcdlmaze.duckdns.org/api/ready/
```

Если выкладка ждёт CI, проверьте последние пуши обеих веток. После сбоя исправьте причину и отправьте новый коммит. При ошибке сборки сайт продолжает работать. Перед миграцией или переключением сохраняется журнал `/var/lib/maze-deploy/pending.json`. После прерывания служба сначала возвращает сохранённые версии. Не удаляйте журнал во время восстановления.

Для обслуживания остановите таймер командой `sudo systemctl disable --now maze-deploy.timer` и дождитесь завершения уже запущенной службы. Возобновить автопубликацию можно командой `sudo systemctl enable --now maze-deploy.timer`. Для планового возврата к предыдущему коду можно отправить в `main` коммит с обратными изменениями, сохранив уже применённые совместимые миграции.
