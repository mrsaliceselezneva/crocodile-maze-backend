from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import DEFAULT_DB_ALIAS, connections

from users.services import bind_personal_avatar


class Command(BaseCommand):
    help = "Однократно привязать личный аватар в обновлённой базе по подтверждённому ID."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("user_id", type=int, help="ID владельца из GET /api/auth/me/")
        parser.add_argument("--database", default=DEFAULT_DB_ALIAS, choices=connections)

    def handle(self, *args: Any, **options: Any) -> str:
        user_id = options["user_id"]
        try:
            changed = bind_personal_avatar(user_id, using=options["database"])
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        if changed:
            return f"Личный аватар привязан к пользователю ID {user_id}."
        return f"Привязка к ID {user_id} уже существует. Изменений нет."
