"""Pull only green main revisions. Run from a root-owned installation, never a checkout."""
import fcntl
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import time
import uuid

if __package__:
    from . import github_gate
else:
    import github_gate

LIVE = Path("/srv/maze")
RELEASES = Path("/srv/maze-releases")
STATE = Path("/var/lib/maze-deploy")
DOMAIN = "crcdlmaze.duckdns.org"


def write(path, data):
    temporary = path.with_name("." + path.name + "-" + uuid.uuid4().hex)
    with temporary.open("x") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
    temporary.replace(path)


def current():
    versions = dict(line.split() for line in (LIVE / "VERSIONS").read_text().splitlines())
    if versions.keys() != github_gate.REPOSITORIES.keys() or not all(
        re.fullmatch("[0-9a-f]{40}", sha) for sha in versions.values()
    ):
        raise ValueError("Invalid live VERSIONS")
    return versions


def mark(versions):
    write(LIVE / "VERSIONS", "".join(f"{key} {versions[key]}\n" for key in github_gate.REPOSITORIES))
    write(LIVE / "frontend/release.json", json.dumps(versions) + "\n")


def switch(project, target):
    link = LIVE / project
    if not link.is_symlink() or target.parent.parent != RELEASES or not target.is_dir():
        raise ValueError(f"Unexpected release path for {project}")
    new = LIVE / ("." + project + "-" + uuid.uuid4().hex)
    new.symlink_to(target, target_is_directory=True)
    new.replace(link)


def systemctl(*args):
    subprocess.run(["systemctl", *args], check=True)


def manage(backend, *args):
    subprocess.run(["runuser", "-u", "maze", "--", backend / "deploy/manage", *args], check=True)


def migrate(backend):
    manage(backend, "migrate", "--noinput")
    manage(backend, "migrate", "--check")


def verify():
    # smoke.py is installed alongside this file, outside /srv/maze.
    import smoke
    for attempt in range(10):
        try:
            for unit in ("maze.service", "maze-rewards.service"):
                systemctl("is-active", "--quiet", unit)
            smoke.check(DOMAIN)
            return
        except (OSError, ValueError, RuntimeError, subprocess.CalledProcessError):
            if attempt == 9:
                raise
            time.sleep(2)


def recover():
    pending = STATE / "pending.json"
    if not pending.exists():
        return
    print("Recovering previous release")
    previous = json.loads(pending.read_text())
    targets = previous["targets"]
    if "backend" in targets:
        systemctl("stop", "maze.service", "maze-rewards.service")
    for project, target in targets.items():
        switch(project, Path(target))
    if "backend" in targets:
        systemctl("start", "maze.service", "maze-rewards.service")
    verify()
    mark(previous["versions"])
    pending.unlink()


def activate(versions, candidates):
    previous = {
        "versions": current(),
        "targets": {key: str((LIVE / key).readlink()) for key in candidates},
    }
    pending = STATE / "pending.json"
    write(pending, json.dumps(previous))
    try:
        if "backend" in candidates:
            systemctl("stop", "maze.service", "maze-rewards.service")
            systemctl("start", "maze-backup.service")
            migrate(candidates["backend"])
        for project, target in candidates.items():
            switch(project, target)
        if "backend" in candidates:
            systemctl("start", "maze.service", "maze-rewards.service")
        verify()
        mark(versions)
        pending.unlink()
    except BaseException:
        recover()
        raise
    print("Deployed", versions)


def preserve_assets(target):
    # A tab can still request lazy chunks from the previous frontend.
    assets = target / "frontend/assets"
    if not assets.is_dir() or any(
        p.is_symlink() or not (p.is_dir() or p.is_file()) for p in (target / "frontend").rglob("*")
    ):
        raise ValueError("Unsafe frontend build")
    names = sorted(p.name for p in assets.iterdir() if p.is_file())
    write(target / "assets.json", json.dumps(names))
    old = (LIVE / "frontend").resolve()
    manifest = old.parent / "assets.json"
    original = set(json.loads(manifest.read_text())) if manifest.exists() else None
    for path in (old / "assets").iterdir():
        if original is not None and path.name not in original:
            continue
        if not path.is_file() or path.is_symlink():
            continue
        destination = assets / path.name
        if not destination.exists():
            os.link(path, destination)
        elif path.read_bytes() != destination.read_bytes():
            raise ValueError(f"Immutable asset changed: {path.name}")


def build(target, changes):
    # The build runs in a separate cgroup. Only initialise a fresh release directory.
    target.mkdir(mode=0o755)
    shutil.chown(target, user="maze-build", group="maze-build")
    subprocess.run([
        "systemd-run", "--quiet", "--wait", "--pipe", "--collect",
        "--uid=maze-build", f"--working-directory={target}",
        "--setenv=HOME=/var/cache/maze-build", "-p", "ProtectSystem=strict",
        "-p", f"ReadWritePaths={target} /var/cache/maze-build", "-p", "PrivateTmp=yes",
        "-p", "ProtectHome=yes", "-p", "NoNewPrivileges=yes", "-p", "RestrictSUIDSGID=yes",
        "-p", "InaccessiblePaths=/etc/maze /var/lib/maze /run/postgresql /var/backups/maze",
        "-p", "CPUQuota=75%", "-p", "MemoryMax=900M", "-p", "Nice=10", "-p", "RuntimeMaxSec=540",
        "/bin/bash", "/usr/local/lib/maze-deploy/build.sh",
        changes.get("backend", "-"), changes.get("frontend", "-"),
    ], check=True)
    subprocess.run(["chown", "-hR", "root:root", target], check=True)
    # Seal permissions before exposing any files to the runtime or Caddy.
    subprocess.run(["chmod", "-R", "go-w", target], check=True)
    for project in changes:
        component = target / project
        if component.is_symlink() or not component.is_dir():
            raise RuntimeError(f"Invalid build directory: {project}")
    if "frontend" in changes:
        preserve_assets(target)
    if "backend" in changes:
        manage(target / "backend", "check", "--deploy", "--database", "default")


def clean():
    # Keep live directories, bootstrap, and the most recent releases for inspection.
    live = {(LIVE / part).resolve().parent for part in github_gate.REPOSITORIES}
    owned = sorted((p for p in RELEASES.iterdir() if re.fullmatch(r"release-[0-9]+-[0-9a-f]{12}", p.name)),
                   reverse=True)
    for path in owned[4:]:
        if path not in live:
            shutil.rmtree(path)


def due(versions):
    # Avoid polling the public REST API indefinitely on red CI. A new push is immediate.
    state = STATE / "retry.json"
    previous = json.loads(state.read_text()) if state.exists() else {}
    delay = 40
    if previous.get("versions") == versions:
        if time.time() < previous["until"]:
            return False
        delay = min(300, previous["delay"] * 2)
    write(state, json.dumps({"versions": versions, "delay": delay, "until": time.time() + delay}))
    return True


def update():
    recover()
    installed = current()
    versions = github_gate.heads()
    changes = {project: sha for project, sha in versions.items() if installed[project] != sha}
    if not changes or not due(versions):
        return
    if not github_gate.ready(versions):
        print("Waiting for successful Actions push runs", versions)
        return
    print("Building", changes)
    clean()
    target = RELEASES / f"release-{int(time.time())}-{uuid.uuid4().hex[:12]}"
    build(target, changes)
    if github_gate.heads() != versions or not github_gate.ready(versions):
        print("main or CI changed during build. Skipping publication.")
        return
    # A bad migration or startup must not take the site down every minute.
    # A fresh commit still bypasses this cooldown.
    write(STATE / "retry.json", json.dumps({
        "versions": versions, "delay": 300, "until": time.time() + 3600,
    }))
    activate(versions, {part: target / part for part in changes})
    (STATE / "retry.json").unlink(missing_ok=True)
    clean()


def bootstrap():
    from ctypes import CDLL, get_errno

    versions = current()
    verify()
    original = RELEASES / "bootstrap"
    original.mkdir(exist_ok=True)
    for part in versions:
        path = LIVE / part
        if not path.is_symlink():
            destination = original / part
            # Linux renameat2(RENAME_EXCHANGE) swaps an existing directory and
            # its new link in a single operation. Both are on the same filesystem.
            if not destination.is_symlink():
                destination.symlink_to(destination, target_is_directory=True)
            if destination.readlink() != destination:
                raise ValueError(f"Unexpected bootstrap directory: {destination}")
            if CDLL(None, use_errno=True).renameat2(-100, bytes(path), -100, bytes(destination), 2):
                raise OSError(get_errno(), f"Cannot exchange {path} and {destination}")
    verify()
    mark(versions)


if __name__ == "__main__":
    os.umask(0o022)
    with (STATE / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if sys.argv[1:] == ["--bootstrap"]:
            bootstrap()
        elif len(sys.argv) == 1:
            update()
        else:
            raise SystemExit("usage: publish.py [--bootstrap]")
