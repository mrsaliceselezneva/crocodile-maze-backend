from collections import Counter, deque
from importlib import import_module
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.test import Client, SimpleTestCase, TestCase
from django.urls import reverse

from catalog.models import ItemTemplate, MonsterTemplate
from catalog.starter_catalog import build_monsters
from expeditions.models import Assignment, Progress, StudyGroup
from expeditions.patrol import Passages
from expeditions.test_groups import maze
from maze.models import Maze
from maze.starter_maps import build_maps
from posts.models import Post
from users.models import PersonalAvatarBinding, Role, User
from users.testing import bearer_client

from .checks import check_database_locale


class ReleaseTests(TestCase):
    @staticmethod
    def system_news():
        for module in ("0021_maneuvers_and_history", "0022_adventures"):
            news = import_module(f"posts.migrations.{module}")
            yield news.TITLE, news.BODY
        yield from import_module("posts.migrations.0023_maze_guides").GUIDES

    def test_setup_refuses_edited_or_duplicated_system_news(self):
        Post.objects.get_or_create(is_rules=True, defaults={"title": "Правила", "body": "Правила"})
        Post.objects.filter(is_rules=False).delete()
        for title, body in self.system_news():
            post = Post.objects.create(title=title, body=body)
            for change in ({"body": "Правки"}, {"revision": 2}, {"title": "Новая версия"}):
                with self.subTest(title=title, change=change):
                    Post.objects.filter(pk=post.pk).update(**change)
                    with self.assertRaisesMessage(CommandError, "содержимое ленты"):
                        call_command("init_release", without_catalog=True, stdout=StringIO())
                    post.save()
            Post.objects.create(title=title, body=body)
            with self.assertRaisesMessage(CommandError, "содержимое ленты"):
                call_command("init_release", without_catalog=True, stdout=StringIO())
            Post.objects.filter(is_rules=False).delete()

    def test_setup_refuses_custom_news(self):
        Post.objects.get_or_create(is_rules=True, defaults={"title": "Правила", "body": "Правила"})
        Post.objects.create(title="Новость", body="Соревнования открыты")
        with self.assertRaisesMessage(CommandError, "содержимое ленты"):
            call_command("init_release", without_catalog=True, stdout=StringIO())
        self.assertFalse(User.objects.exists())

    def test_setup_one_owner_and_refuse_to_modify_existing_database(self):
        Post.objects.get_or_create(is_rules=True, defaults={"title": "Правила", "body": "Правила"})
        for title, body in self.system_news():
            Post.objects.get_or_create(title=title, body=body, author_id=None)
        self.assertEqual(Post.objects.filter(is_rules=False).count(), 4)
        self.assertEqual(self.client.get("/api/ready/").status_code, 503)

        def create(name, **kwargs):
            self.assertEqual(name, "createsuperuser")
            self.assertTrue(kwargs["interactive"])
            User.objects.create_superuser(username="owner", password=None)

        with patch("core.management.commands.init_release.call_command", side_effect=create):
            call_command("init_release", without_catalog=True, stdout=StringIO())
        owner = User.objects.get()
        self.assertEqual(owner.role.code, "ADMIN")
        self.assertEqual(PersonalAvatarBinding.objects.get().owner, owner)
        self.assertFalse(Maze.objects.exists())
        self.assertFalse(MonsterTemplate.objects.exists())
        self.assertEqual(self.client.get("/api/ready/").json(), {"ready": True})
        with self.assertRaises(CommandError):
            call_command("init_release")
        self.assertEqual(User.objects.count(), 1)

    def install(self):
        Post.objects.get_or_create(is_rules=True, defaults={"title": "Правила", "body": "Правила"})
        media = self.enterContext(TemporaryDirectory())
        self.media = Path(media)
        self.enterContext(self.settings(MEDIA_ROOT=media))

        def commands(name, **kwargs):
            if name == "createsuperuser":
                User.objects.create_superuser(username="owner", password=None)
            else:
                call_command(name, **kwargs)

        output = StringIO()
        with patch("core.management.commands.init_release.call_command", side_effect=commands):
            call_command("init_release", stdout=output)
        return output.getvalue()

    def test_release_maps_have_real_catalog_links_and_can_be_assigned_by_admin(self):
        output = self.install()
        owner = User.objects.get()
        self.assertFalse(StudyGroup.objects.exists())
        self.assertFalse(Assignment.objects.exists())
        self.assertFalse(Progress.objects.exists())
        maps = list(Maze.objects.order_by("pk"))
        self.assertEqual([m.path_length for m in maps], [10, 15, 34, 47])
        catalog = dict(MonsterTemplate.objects.values_list("pk", "kind"))
        seen = set()
        for saved, title in zip(maps, ("Тропа испытаний", "Остров горна", "Ледяные мосты", "Цитадель грозы"), strict=True):
            self.assertIn(f"{saved.code} · {title}", output)
            self.assertEqual((saved.owner_id, saved.status, saved.generation), (owner.pk, "READY", "MANUAL"))
            enemies = [o for o in saved.placements if "monster_id" in o]
            counts = Counter(o["monster_id"] for o in enemies)
            self.assertEqual(dict(saved.monsters.values_list("monster_id", "count")), counts)
            for entry in enemies:
                kind = catalog[entry["monster_id"]]
                self.assertEqual(entry["type"], "CHEST" if kind == "MIMIC" else "MONSTER")
            seen.update(counts)
        self.assertEqual(seen, set(catalog))
        with self.assertRaises(CommandError):
            call_command("init_release", stdout=StringIO())
        self.assertEqual(Maze.objects.count(), 4)

        admin = bearer_client(owner)
        ids = [row.pk for row in maps]
        page = admin.get("/api/admin/mazes/", {"status": "READY", "mine": "true"}).json()
        self.assertCountEqual([row["id"] for row in page["results"]], ids)
        group = admin.post("/api/admin/groups/", {"name": "Класс"}, content_type="application/json").json()
        assigned = admin.post(
            f"/api/admin/groups/{group['id']}/mazes/", {"maze_ids": ids}, content_type="application/json",
        )
        self.assertEqual(assigned.status_code, 200, assigned.content)
        self.assertEqual(list(Assignment.objects.order_by("pk").values_list("maze_id", flat=True)), ids)
        self.assertEqual(Maze.objects.filter(status="IN_USE").count(), 4)
        self.assertFalse(Progress.objects.exists())

    def test_invalid_map_rolls_back_first_setup_including_uploaded_images(self):
        with patch("maze.starter_maps.save_maze", side_effect=CommandError("Ошибка карты")):
            with self.assertRaisesMessage(CommandError, "Ошибка карты"):
                self.install()
        for model in (Maze, MonsterTemplate, ItemTemplate, User):
            self.assertFalse(model.objects.exists())
        self.assertFalse(list(self.media.rglob("*.png")))

    def test_setup_does_not_promote_a_registered_guest(self):
        guest = User.objects.create_user(username="visitor", role=Role.objects.get(code="GUEST"))
        with self.assertRaises(CommandError):
            call_command("init_release")
        guest.refresh_from_db()
        self.assertFalse(guest.is_superuser)
        self.assertEqual(guest.role.code, "GUEST")
        self.assertEqual(self.client.get("/api/ready/").status_code, 503)

    def test_readiness_fails_closed_and_liveness_works_when_postgres_is_offline(self):
        with patch("core.views.User.objects.filter", side_effect=OperationalError("private")):
            response = self.client.get("/api/ready/")
            self.assertEqual((response.status_code, response.json()), (503, {"ready": False}))
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(self.client.get("/api/health/").status_code, 200)

    def test_registration_to_first_finish_without_manual_grants(self):
        admin = bearer_client(User.objects.create_superuser(username="teacher_admin"))
        student = Client(enforce_csrf_checks=True)
        student.get(reverse("csrf-cookie"))
        headers = {"HTTP_X_CSRFTOKEN": student.cookies["csrftoken"].value}
        credentials = {"username": "pilot", "password": "Jasper8_Strong"}
        created = student.post(
            reverse("register"), {**credentials, "first_name": "Алиса", "last_name": "Синицына"},
            content_type="application/json", **headers,
        )
        self.assertEqual(created.status_code, 201)
        pk = created.json()["id"]
        self.assertEqual(created.json()["role"], "GUEST")
        token = student.post(reverse("login"), credentials, content_type="application/json", **headers).json()["access"]
        student.defaults["HTTP_AUTHORIZATION"] = f"Bearer {token}"
        self.assertEqual(student.get("/api/game/").status_code, 403)
        self.assertEqual(admin.post(reverse("approve-registration-request", args=[pk])).status_code, 204)
        group = admin.post("/api/admin/groups/", {"name": "Пилот"}, content_type="application/json").json()
        path = f"/api/admin/groups/{group['id']}/"
        for endpoint, body in (
            ("students/", {"student_ids": [pk]}),
            ("mazes/", {"maze_ids": [maze().pk, maze().pk]}),
        ):
            self.assertEqual(admin.post(path + endpoint, body, content_type="application/json").status_code, 200)
        first, second = student.get("/api/game/").json()["results"]
        self.assertFalse(first["locked"])
        self.assertTrue(second["locked"])
        path = f"/api/game/{first['id']}/"
        start = student.post(path + "start/", {}, content_type="application/json").json()
        self.assertEqual((start["steps"], start["hero"]["mana"], start["hero"]["health"]), (1, 5, 5))
        finish = student.post(
            path + "move/", {"direction": "RIGHT", "revision": start["revision"]}, content_type="application/json",
        ).json()
        self.assertEqual((finish["event"], finish["steps"], finish["winner"]), ("FINISH", 0, "pilot"))
        self.assertTrue(student.get("/api/game/").json()["results"][1]["locked"])

    def test_deploy_detects_database_without_unicode_case_mapping(self):
        with patch("core.checks.connections") as connections:
            query = connections["default"].cursor.return_value.__enter__.return_value
            query.fetchone.return_value = ("ЯЁ", "тест")
            self.assertEqual(check_database_locale(None, databases=["default"])[0].id, "maze.E002")
            query.fetchone.return_value = ("яё", "ТЕСТ")
            self.assertEqual(check_database_locale(None, databases=["default"]), [])


class StarterMapTests(SimpleTestCase):
    @staticmethod
    def distances(board, start, blocked):
        paths = Passages(board, blocked)
        seen = {start: 0}
        todo = deque([start])
        while todo:
            cell = todo.popleft()
            for neighbor in paths.neighbors(cell):
                if neighbor not in seen:
                    seen[neighbor] = seen[cell] + 1
                    todo.append(neighbor)
        return seen

    def test_full_reachability_and_route_around_all_possible_patrols(self):
        # Номера шаблонов не обязаны начинаться с единицы и идти в порядке каталога.
        templates = build_monsters()
        for row in templates:
            row.pk += 1000
        by_id = {row.pk: row for row in templates}
        plans = build_maps(reversed(templates))
        for (title, fields), expected in zip(plans, (10, 17, 46, 73), strict=True):
            with self.subTest(title=title):
                objects = fields.pop("objects")
                board = Maze(**fields, placements=objects)
                sites = {obj["index"]: obj["type"] for obj in objects if "monster_id" not in obj}
                start = next(cell for cell, kind in sites.items() if kind == "START")
                finish = next(cell for cell, kind in sites.items() if kind == "FINISH")
                self.assertEqual(len(self.distances(board, start, {finish})), board.width * board.height - 1)
                patrols = Passages(board, set(sites))
                homes = {obj["index"]: by_id[obj["monster_id"]] for obj in objects if "monster_id" in obj}
                hazards = set()
                for home, monster in homes.items():
                    if monster.radius:
                        self.assertTrue(set(patrols.neighbors(home)) - homes.keys(), monster.name)
                    hazards.update(patrols.territory(home, monster.radius))
                clear = self.distances(board, start, hazards)
                self.assertEqual(clear[finish], expected)
                for label in ("MERCHANT", "CAMP"):
                    self.assertLessEqual(min(clear.get(i, 999) for i in sites if sites[i] == label), 2)

    def test_no_silent_substitution_for_missing_or_duplicate_enemies(self):
        templates = build_monsters()
        with self.assertRaises(CommandError):
            build_maps([*templates, templates[0]])
        templates[-1].is_active = False
        with self.assertRaises(CommandError):
            build_maps(templates)
