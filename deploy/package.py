"""Build the server bundle from two clean commits. Does not read the user's database."""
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
    if path.parts[0] == "deploy":
        return path.name != "package.py" and path.suffix not in {".env", ".dump", ".gz"}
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
    parser.add_argument("frontend", type=Path)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    output = args.output.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    backend = Path(__file__).resolve().parents[1]
    frontend = args.frontend.resolve()
    with tempfile.TemporaryDirectory() as work:
        root = Path(work)
        api, web = root / "backend", root / "web"
        api_revision = checkout(backend, api, root / "backend.tar")
        ui_revision = checkout(frontend, web, root / "frontend.tar")
        subprocess.run(["npm", "ci", "--ignore-scripts", "--no-audit", "--no-fund"], cwd=web, check=True)
        subprocess.run(["npm", "run", "verify"], cwd=web, check=True)
        (root / "VERSIONS").write_text(f"backend {api_revision}\nfrontend {ui_revision}\n")
        with tarfile.open(output, "x:gz") as tar:
            for path in sorted(api.rglob("*")):
                if path.is_file() and not path.is_symlink() and include(path.relative_to(api)):
                    tar.add(path, "backend/" + str(path.relative_to(api)), recursive=False)
            tar.add(web / "dist", "frontend")
            tar.add(root / "VERSIONS", "VERSIONS")
    with output.open("rb") as file:
        digest = hashlib.file_digest(file, "sha256").hexdigest()
    output.with_name(output.name + ".sha256").write_text(f"{digest}  {output.name}\n")
    print(output)


if __name__ == "__main__":
    main()
