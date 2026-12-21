"""Настройка первого запуска. Не переносит данные из рабочей копии."""
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from catalog.models import ItemTemplate, MonsterTemplate
from expeditions.models import StudyGroup
from maze.models import Maze
from posts.models import Post
from users.models import Role, User


class Command(BaseCommand):
    help = "Создать первого администратора в чистой базе и установить игровой каталог."

    def add_arguments(self, parser):
        parser.add_argument("--without-catalog", action="store_true", help="Не добавлять шаблоны предметов и монстров.")

    @transaction.atomic
    def handle(self, *args, **options):
        # Два запуска первой установки не должны создавать двух владельцев.
        Role.objects.select_for_update().get(code=Role.Code.ADMIN)
        if any(model.objects.exists() for model in (User, StudyGroup, Maze, ItemTemplate, MonsterTemplate)):
            raise CommandError("База уже содержит данные. Первый запуск отменён. Для обновлений используйте migrate.")
        if not Post.objects.filter(is_rules=True).exists() or Post.objects.exclude(is_rules=True).exists():
            raise CommandError("Проверьте миграции и содержимое ленты перед первым запуском.")

        self.stdout.write("Создайте свой аккаунт. Логин будет использоваться для входа в игру.")
        call_command("createsuperuser", interactive=True, stdout=self.stdout, stderr=self.stderr)
        if not User.objects.filter(is_superuser=True, role__code=Role.Code.ADMIN, is_active=True).exists():
            raise CommandError("Администратор не создан. Запустите установку из интерактивного терминала.")
        if not options["without_catalog"]:
            call_command("seed_catalog", stdout=self.stdout)
        self.stdout.write(self.style.SUCCESS("Первый администратор создан. Учеников, групп и карт пока нет."))
