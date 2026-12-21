#!/usr/bin/env bash
# Called only by the isolated build service. No application or GitHub credentials.
set -euo pipefail
umask 022
test "$(id -un)" = maze-build
export PATH=/opt/maze-node/bin:/usr/bin:/bin
export GIT_TERMINAL_PROMPT=0 GIT_ALLOW_PROTOCOL=https GIT_CONFIG_GLOBAL=/dev/null
export PIP_DISABLE_PIP_VERSION_CHECK=1
dest=$PWD
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

checkout() {
    local project=$1 sha=$2
    [[ $sha =~ ^[0-9a-f]{40}$ ]]
    git -c http.followRedirects=false clone -q --depth=1 --no-tags --single-branch -b main \
        "https://github.com/mrsaliceselezneva/crocodile-maze-$project.git" "$work/$project"
    cd "$work/$project"
    test "$(git rev-parse HEAD)" = "$sha"
}

if [[ $1 != - ]]; then
    checkout backend "$1"
    python3 deploy/package.py --backend-only "$work/api.tar.gz"
    tar -xzf "$work/api.tar.gz" -C "$dest" backend --no-same-owner
    cd "$dest/backend"
    test -x deploy/manage && test -x deploy/backup/backup.sh || exit 1
    python3 -m venv --copies .venv
    .venv/bin/python -m pip install -q --only-binary=:all: -r deploy/requirements.txt
    .venv/bin/python -m pip check
fi
if [[ $2 != - ]]; then
    checkout frontend "$2"
    npm ci --ignore-scripts --no-audit --no-fund
    npm run build -- --logLevel warn
    test -s dist/index.html
    test -d dist/assets
    test ! -e dist/release.json
    if [[ -n $(find dist \( ! -type f ! -type d -o -name '.env*' -o -name '*.map' \) -print -quit) ]]; then
        echo 'Unexpected file in dist' >&2
        exit 1
    fi
    cp -R dist "$dest/frontend"
fi
