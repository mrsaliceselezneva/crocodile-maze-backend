"""Build a combined release or a standalone backend from clean commits."""
import argparse
import hashlib
from pathlib import Path
import subprocess
import tarfile
import tempfile


def git(root, *args):
    return subprocess.check_output(["git", "-C", root, *args], text=True).strip()


def checkout(root, target, scratch):
    if git(root, "status", "--porcelain"):
        raise SystemExit(f"Сначала сохраните изменения в {root}.")
    revision = git(root, "rev-parse", "HEAD")
    git(root, "archive", "-o", str(scratch), revision)
    with tarfile.open(scratch) as src:
        src.extractall(target, filter="data")
    return revision


def include(path):
    if any(part.startswith(".") or part in {"fixtures", "tests", "__pycache__"} for part in path.parts):
        return False
    # Host automation is installed separately from reviewed sources, never from a game release.
    if path.parts[:2] == ("deploy", "auto"):
        return False
    if path.parts[0] == "deploy":
        # Keep credentials, generated configuration and database exports out of releases.
        return path.name in {"manage", "requirements.txt", "Caddyfile.template", "README.md"} or (
            path.suffix in {".py", ".sh", ".service", ".timer"}
            and path.name != "package.py" and not path.name.startswith("test")
        )
    if path.parts[0] == "docs":
        return path.name in {"pilot-balance.md", "solutions.md"}
    if path.parts[:2] == ("catalog", "art"):
        return path.suffix == ".png"
    return (
        path.suffix == ".py"
        and path.parts[0] in {"manage.py", "catalog", "config", "core", "expeditions", "inventory", "maze", "posts", "users"}
        and not path.name.startswith("test")
    )


def main():
    parser = argparse.ArgumentParser(description="Собрать архив для установки на сервер игры")
    parser.add_argument("--backend-only", action="store_true", help="Собрать только сервер для CI")
    parser.add_argument("frontend", type=Path, nargs="?")
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    if args.backend_only != (args.frontend is None):
        parser.error("Укажите либо каталог фронтенда, либо --backend-only.")
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    backend = Path(__file__).resolve().parents[1]
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        api, web = root / "backend", root / "web"
        api_revision = checkout(backend, api, root / "backend.tar")
        versions = f"backend {api_revision}\n"
        if not args.backend_only:
            ui_revision = checkout(args.frontend.resolve(), web, root / "frontend.tar")
            subprocess.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=web, check=True)
            subprocess.run(["npm", "run", "verify"], cwd=web, check=True)
            versions += f"frontend {ui_revision}\n"
        (root / "VERSIONS").write_text(versions)
        with tarfile.open(output, "x:gz") as tar:
            for path in sorted(api.rglob("*")):
                if path.is_file() and not path.is_symlink() and include(path.relative_to(api)):
                    tar.add(path, "backend/" + str(path.relative_to(api)), recursive=False)
            if not args.backend_only:
                tar.add(web / "dist", "frontend")
            tar.add(root / "VERSIONS", "VERSIONS")
    with output.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    output.with_name(output.name + ".sha256").write_text(f"{digest}  {output.name}\n")
    print(output)


if __name__ == "__main__":
    main()
