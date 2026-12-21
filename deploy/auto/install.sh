#!/usr/bin/env bash
# Install reviewed files from a root-owned staging directory.
set -euo pipefail
test "$(id -u)" -eq 0
cd "$(dirname "$0")"
bash prepare.sh
systemd-analyze verify "$PWD"/maze-deploy.{service,timer}
systemctl stop maze-deploy.timer 2>/dev/null || true
if [[ $(systemctl show -p ActiveState --value maze-deploy.service) =~ ^(active|activating|deactivating)$ ]]; then
    systemctl start maze-deploy.timer
    echo 'Publisher is busy. Wait until it exits.' >&2
    exit 1
fi
install -m 0644 github_gate.py publish.py smoke.py build.sh /usr/local/lib/maze-deploy/
install -m 0644 maze-deploy.{service,timer} /etc/systemd/system/
systemctl daemon-reload
if [[ ! -L /srv/maze/backend || ! -L /srv/maze/frontend ]]; then
    python3 -B -u /usr/local/lib/maze-deploy/publish.py --bootstrap
fi
systemctl enable --now maze-deploy.timer
systemctl list-timers --no-pager maze-deploy.timer
