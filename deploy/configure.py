"""Generate host-specific settings once, without embedding any secret into the package."""
import argparse
import os
import re
import secrets
from pathlib import Path


def main():
    parser = argparse.ArgumentParser(description="Подготовить настройки первого запуска Crocodile Maze.")
    parser.add_argument("domain", help="Домен игры, например maze.example.org")
    parser.add_argument("--directory", type=Path, default=Path("/etc/maze"))
    args = parser.parse_args()
    domain = args.domain.lower()
    if len(domain) > 253 or "." not in domain or not all(
        re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
        for label in domain.split(".")
    ):
        parser.error("Нужен один домен без схемы, пути и порта.")
    directory = args.directory
    directory.mkdir(mode=0o755, parents=True, exist_ok=True)
    env = directory / "maze.env"
    proxy = directory / "Caddyfile"
    if env.exists() or proxy.exists():
        parser.error("Конфигурация уже существует. Текущие ключи и домен сохранены.")
    template = Path(__file__).with_name("Caddyfile.template").read_text()
    with os.fdopen(os.open(env, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as out:
        out.write(f"""DJANGO_SETTINGS_MODULE=config.production
MAZE_DOMAIN={domain}
DJANGO_SECRET_KEY={secrets.token_urlsafe(64)}
JWT_SIGNING_KEY={secrets.token_urlsafe(64)}
DB_NAME=maze
DB_USER=maze
DB_HOST=/var/run/postgresql
DB_PORT=5432
MEDIA_ROOT=/var/lib/maze/media
STATIC_ROOT=/var/lib/maze/static
BACKUP_DIR=/var/backups/maze
CODEFORCES_AUTOSTART=0
""")
    with proxy.open("x") as out:
        out.write(template.replace("__DOMAIN__", domain))
    print(f"Созданы {env} и {proxy}. Ключи остаются на этом сервере.")


if __name__ == "__main__":
    main()
