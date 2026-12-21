#!/usr/bin/env bash
# One-time provisioning for Ubuntu 24.04 x86_64.
set -euo pipefail
test "$(id -u)" -eq 0
test "$(uname -m)" = x86_64
umask 022
node=node-v22.22.3-linux-x64
if [[ ! -x /opt/maze-node/bin/node ]]; then
    work=$(mktemp -d)
    trap 'rm -rf -- "$work"' EXIT
    (
        cd "$work"
        curl -fsS --proto '=https' --retry 2 --max-time 180 -O "https://nodejs.org/dist/v22.22.3/$node.tar.xz"
        echo "2e5d13569282d016861fae7c8f935e741693c269101a5bebcf761a5376d1f99f  $node.tar.xz" | sha256sum -c -
        tar -xJf "$node.tar.xz" --no-same-owner
        test ! -e /opt/maze-node
        mv "$node" /opt/maze-node
    )
fi
test "$(/opt/maze-node/bin/node --version)" = v22.22.3
if ! id -u maze-build >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/cache/maze-build --no-create-home --shell /usr/sbin/nologin maze-build
fi
install -d -o maze-build -g maze-build -m 0700 /var/cache/maze-build
install -d -o root -g root -m 0700 /var/lib/maze-deploy
install -d -o root -g root -m 0755 /usr/local/lib/maze-deploy /srv/maze-releases
! runuser -u maze-build -- test -r /etc/maze/maze.env || exit 1
echo 'Build account and Node.js are ready.'
