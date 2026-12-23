"""Настройка первого запуска. Не переносит данные из рабочей копии."""
from importlib import import_module

from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from catalog.models import ItemTemplate, MonsterTemplate
from expeditions.models import StudyGroup
from maze.models import Maze
from maze.starter_maps import install_starter_maps
from posts.models import Post
from users.models import Role, User


class Command(BaseCommand):
    help = "Создать первого администратора в чистой базе, установить игровой каталог и четыре готовые карты."

    def add_arguments(self, parser):
        parser.add_argument("--without-catalog", action="store_true", help="Пропустить игровой каталог и карты.")

    @transaction.atomic
    def handle(self, *args, **options):
        # Два запуска первой установки не должны создавать двух владельцев.
        Role.objects.select_for_update().get(code=Role.Code.ADMIN)
        if any(model.objects.exists() for model in (User, StudyGroup, Maze, ItemTemplate, MonsterTemplate)):
            raise CommandError("База уже содержит данные. Первый запуск отменён. Для обновлений используйте migrate.")
        announcements = (
            import_module("posts.migrations.0021_maneuvers_and_history"),
            import_module("posts.migrations.0022_adventures"),
        )
        originals = {(None, 1, news.TITLE, news.BODY) for news in announcements}
        guides = import_module("posts.migrations.0023_maze_guides")
        originals.update((None, 1, title, body) for title, body in guides.GUIDES)
        others = list(Post.objects.filter(is_rules=False).values_list(
            "author_id", "revision", "title", "body",
        )[:len(originals) + 1])
        if not Post.objects.filter(is_rules=True).exists() or len(set(others) & originals) != len(others):
            raise CommandError("Проверьте миграции и содержимое ленты перед первым запуском.")

        self.stdout.write("Создайте свой аккаунт. Логин будет использоваться для входа в игру.")
        call_command("createsuperuser", interactive=True, stdout=self.stdout, stderr=self.stderr)
        owner = User.objects.filter(is_superuser=True, role__code=Role.Code.ADMIN, is_active=True).first()
        if not owner:
            raise CommandError("Администратор не создан. Запустите установку из интерактивного терминала.")
        if not options["without_catalog"]:
            call_command("seed_catalog", stdout=self.stdout)
            try:
                maps = install_starter_maps(owner)
            except Exception:
                # Перед seed_catalog обе таблицы были пусты. При откате установки
                # PostgreSQL отменит добавление строк, но не удалит их файлы.
                for model in (ItemTemplate, MonsterTemplate):
                    for row in model.objects.exclude(image="").only("image"):
                        row.image.storage.delete(row.image.name)
                raise
            for title, maze in maps:
                self.stdout.write(
                    f"{maze.code} · {title} · {maze.width}×{maze.height} · кратчайший путь {maze.path_length}"
                )
        self.stdout.write(self.style.SUCCESS("Первый администратор создан. Учеников, групп и назначений пока нет."))
