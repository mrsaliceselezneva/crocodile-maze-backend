from tempfile import TemporaryDirectory

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.utils import timezone

from catalog.models import MonsterTemplate
from catalog.test_monsters import MONSTERS
from catalog.tests import ITEMS, png
from expeditions.models import Assignment, Progress, StudyGroup
from expeditions.test_game import assign
from users.models import Role, User
from users.testing import bearer_client

from .models import Maze, MazeStatus
from .tests import DRAFT, GENERATE, JSON, MAZES, PARAMS, READY


class TeacherMazeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        teacher = Role.objects.get(code="TEACHER")
        cls.teacher = User.objects.create_user(
            username="teacher", first_name="Анна", last_name="Соколова", role=teacher,
        )
        cls.other = User.objects.create_user(username="other", role=teacher)
        cls.admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        cls.wolf = MonsterTemplate.objects.create(name="Волк", health=5, coins=1, radius=2)
        cls.wolf.attacks.create(effect="DAMAGE", value=2, speed=1)

    def setUp(self):
        self.client = bearer_client(self.teacher)
        self.admin_client = bearer_client(self.admin)

    def create(self, client, data):
        reply = client.post(MAZES, data, content_type=JSON)
        self.assertEqual(reply.status_code, 201, reply.content)
        self.assertTrue(reply.json()["can_edit"])
        self.assertNotIn("owner_id", reply.json())
        self.assertNotIn("owner", reply.json())
        return reply.json()["id"]

    def test_generate_save_publish_unpublish_copy_and_delete_own_maze(self):
        params = {**PARAMS, "monsters": [{"monster_id": self.wolf.pk, "count": 1}]}
        generated = self.client.post(GENERATE, params, content_type=JSON)
        self.assertEqual(generated.status_code, 200)
        self.assertFalse(Maze.objects.exists())
        layout = {**generated.json(), "generation": "FULL", "min_path": params["min_path"]}
        pk = self.create(self.client, {**layout, "status": "DRAFT"})
        self.assertEqual(Maze.objects.get(pk=pk).owner_id, self.teacher.pk)
        url = f"{MAZES}{pk}/"
        for revision, status in enumerate(("READY", "DRAFT"), 1):
            reply = self.client.put(url, {**layout, "status": status, "revision": revision}, content_type=JSON)
            self.assertEqual(reply.status_code, 200, reply.content)
            self.assertTrue(reply.json()["can_edit"])
            self.assertEqual(reply.json()["status"], status)
        self.assertEqual(self.client.post(url + "copy/", {"revision": 1}, content_type=JSON).status_code, 409)
        copy = self.client.post(url + "copy/", {"revision": 3}, content_type=JSON)
        self.assertEqual(copy.status_code, 201)
        self.assertTrue(copy.json()["can_edit"])
        self.assertEqual(Maze.objects.get(pk=copy.json()["id"]).owner_id, self.teacher.pk)
        self.assertEqual(self.client.delete(url + "?revision=3").status_code, 204)

    def test_shared_map_is_visible_once_for_current_assignments_and_never_writable(self):
        ours = self.create(self.client, DRAFT)
        foreign = self.create(bearer_client(self.other), READY)
        private = self.create(self.admin_client, DRAFT)
        maze = Maze.objects.get(pk=foreign)
        maze.status = MazeStatus.IN_USE
        maze.save()
        groups = [StudyGroup.objects.create(name=name, teacher=self.teacher) for name in ("А", "Б")]
        first, second = [assign(group, maze) for group in groups]
        page = self.client.get(MAZES).json()
        self.assertEqual(page["count"], 2)
        permissions = [(row["id"], row["can_edit"]) for row in page["results"]]
        self.assertCountEqual(permissions, [(ours, True), (foreign, False)])
        creators = {row["id"]: row["creator"]["id"] for row in page["results"]}
        self.assertEqual(creators, {ours: self.teacher.pk, foreign: self.other.pk})
        detail = self.client.get(f"{MAZES}{foreign}/").json()
        self.assertFalse(detail["can_edit"])
        self.assertEqual(detail["creator"]["id"], self.other.pk)
        self.assertEqual(self.client.get(MAZES, {"search": f"MZ-{private}"}).json()["count"], 0)
        self.assertEqual(self.client.get(f"{MAZES}{private}/").status_code, 404)
        for pk in (foreign, private):
            url = f"{MAZES}{pk}/"
            self.assertEqual(self.client.put(url, {**DRAFT, "revision": 1}, content_type=JSON).status_code, 404)
            self.assertEqual(self.client.post(url + "copy/", {"revision": 1}, content_type=JSON).status_code, 404)
            self.assertEqual(self.client.post(
                url + "rename/", {"revision": 1, "name": "Чужая"}, content_type=JSON,
            ).status_code, 404)
            self.assertEqual(self.client.delete(url).status_code, 404)
        self.assertEqual(Maze.objects.count(), 3)
        first.ended_at = timezone.now()
        first.save()
        self.assertEqual(self.client.get(f"{MAZES}{foreign}/").status_code, 200)
        second.group.teacher = self.other
        second.group.save()
        self.assertEqual(self.client.get(f"{MAZES}{foreign}/").status_code, 404)
        self.assertEqual(self.client.get(MAZES).json()["count"], 1)

    def test_rename_in_use_changes_only_name_and_revision_and_updates_group(self):
        pk = self.create(self.client, {**READY, "name": "Старое название"})
        Maze.objects.filter(pk=pk).update(status=MazeStatus.IN_USE)
        group = StudyGroup.objects.create(name="Класс", teacher=self.other)
        assignment = assign(group, Maze.objects.get(pk=pk))
        user = User.objects.create_user(username="student", role=Role.objects.get(code="STUDENT"))
        group.memberships.create(student=user)
        Progress.objects.create(assignment=assignment, student=user, position=1, moves=1)
        group_before = Assignment.objects.values().get()
        progress_before = Progress.objects.values().get()
        url = f"{MAZES}{pk}/"
        before = self.client.get(url).json()
        data = {"revision": 1, "name": "   Зимний лес  "}
        reply = self.client.post(url + "rename/", data, content_type=JSON)
        self.assertEqual(reply.status_code, 200, reply.content)
        self.assertEqual(reply.json(), {**before, "revision": 2, "name": "Зимний лес"})
        self.assertEqual(self.client.get(url).json(), reply.json())
        group_url = f"/api/admin/groups/{group.pk}/"
        self.assertEqual(bearer_client(self.other).get(group_url).json()["assignments"][0]["name"], "Зимний лес")
        stale = self.admin_client.post(url + "rename/", {**data, "name": "Другое"}, content_type=JSON)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.get(url).json(), reply.json())
        cleared = self.admin_client.post(url + "rename/", {"revision": 2, "name": "  "}, content_type=JSON)
        self.assertEqual(cleared.json(), {**before, "revision": 3, "name": ""})
        self.assertEqual(Assignment.objects.values().get(), group_before)
        self.assertEqual(Progress.objects.values().get(), progress_before)

    def test_create_update_copy_and_search_maze_names(self):
        pk = self.create(self.client, {**DRAFT, "name": "  Долина ёлок  "})
        self.create(self.admin_client, {**DRAFT, "name": "Ёлки"})
        url = f"{MAZES}{pk}/"
        for term in ("ЁЛ", f"MZ-{pk:04d}", str(pk)):
            page = self.client.get(MAZES, {"search": term}).json()
            self.assertEqual([(row["id"], row["name"]) for row in page["results"]], [(pk, "Долина ёлок")])
        saved = self.client.put(url, {**READY, "revision": 1}, content_type=JSON)
        self.assertEqual(saved.json()["name"], "Долина ёлок")
        name = "Я" * 100
        changed = self.client.put(url, {**READY, "revision": 2, "name": f" {name} "}, content_type=JSON)
        self.assertEqual(changed.json()["name"], name)
        for data, expected in (({}, name), ({"name": "  Копия  "}, "Копия"), ({"name": ""}, "")):
            copy = self.client.post(url + "copy/", {"revision": 3, **data}, content_type=JSON)
            self.assertEqual(copy.status_code, 201, copy.content)
            self.assertEqual(copy.json()["name"], expected)
        self.assertEqual(self.client.get(url).json(), changed.json())

    def test_rename_requires_only_text_and_current_integer_revision(self):
        pk = self.create(self.client, DRAFT)
        url = f"{MAZES}{pk}/rename/"
        valid = {"revision": 1, "name": "Болото"}
        for data in (
            {"revision": 1}, {"name": "Мост"}, {**valid, "revision": True}, {**valid, "walls": []},
            *({**valid, "name": bad} for bad in (None, True, 7, ["Лес"], "я" * 101)),
        ):
            self.assertEqual(self.client.post(url, data, content_type=JSON).status_code, 400, data)
        self.assertEqual(Maze.objects.values_list("name", "revision").get(pk=pk), ("", 1))

    def test_mine_filters_before_pagination_and_keeps_unfiltered_admin_access(self):
        ours = self.create(self.client, READY)
        foreign = self.create(self.admin_client, READY)
        Maze.objects.filter(pk=foreign).update(status=MazeStatus.IN_USE)
        assign(StudyGroup.objects.create(name="Класс", teacher=self.teacher), Maze.objects.get(pk=foreign))
        params = {"status": "READY,IN_USE", "page_size": 1}
        self.assertEqual(self.client.get(MAZES, params).json()["count"], 2)
        self.assertEqual(self.admin_client.get(MAZES, params).json()["count"], 2)
        for client, expected in ((self.client, ours), (self.admin_client, foreign)):
            page = client.get(MAZES, {**params, "mine": "true"}).json()
            self.assertEqual(page["count"], 1)
            self.assertEqual([row["id"] for row in page["results"]], [expected])
        self.assertEqual(self.client.get(MAZES, {"mine": "wrong"}).status_code, 400)

    def test_no_owner_spoofing_and_admin_can_manage_old_or_teacher_maps(self):
        pk = self.create(self.client, READY)
        url = f"{MAZES}{pk}/"
        for change in (
            {"owner": self.other.pk}, {"owner_id": self.other.pk}, {"can_edit": True},
            {"creator": {"id": self.other.pk}}, {"creator_id": self.other.pk},
        ):
            payload = {**DRAFT, **change}
            self.assertEqual(self.client.post(MAZES, payload, content_type=JSON).status_code, 400)
            self.assertEqual(self.client.put(url, {**payload, "revision": 1}, content_type=JSON).status_code, 400)
        changed = self.admin_client.put(url, {**DRAFT, "revision": 1}, content_type=JSON)
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.json()["creator"], {
            "id": self.teacher.pk, "username": "teacher", "first_name": "Анна", "last_name": "Соколова",
        })
        self.assertEqual(Maze.objects.get(pk=pk).owner_id, self.teacher.pk)
        copied = self.admin_client.post(url + "copy/", {"revision": 2}, content_type=JSON).json()
        self.assertEqual(copied["creator"]["id"], self.admin.pk)
        self.assertEqual(Maze.objects.get(pk=copied["id"]).owner_id, self.admin.pk)
        self.assertEqual(self.client.get(f"{MAZES}{copied['id']}/").status_code, 404)
        Maze.objects.filter(pk=pk).update(owner=None)
        self.assertEqual(self.client.get(url).status_code, 404)
        legacy = self.admin_client.get(url).json()
        self.assertTrue(legacy["can_edit"])
        self.assertIsNone(legacy["creator"])
        self.assertEqual(self.admin_client.delete(url).status_code, 204)

    def test_owner_can_copy_in_use_but_cannot_change_or_delete_it(self):
        pk = self.create(self.client, READY)
        Maze.objects.filter(pk=pk).update(status=MazeStatus.IN_USE)
        url = f"{MAZES}{pk}/"
        self.assertTrue(self.client.get(url).json()["can_edit"])
        self.assertEqual(self.client.put(url, {**DRAFT, "revision": 1}, content_type=JSON).status_code, 409)
        self.assertEqual(self.client.delete(url).status_code, 409)
        self.assertEqual(self.client.post(url + "copy/", {"revision": 1}, content_type=JSON).status_code, 201)
        User.objects.filter(pk=self.teacher.pk).update(role=Role.objects.get(code="STUDENT"))
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.get(MONSTERS).status_code, 403)

    def test_only_active_monsters_and_their_images_are_available_to_the_editor(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=directory))
        image = png()
        self.wolf.image.save("wolf.png", ContentFile(image))
        url = f"{MONSTERS}{self.wolf.pk}/"
        self.assertEqual(self.client.get(url).json(), self.admin_client.get(url).json())
        page = self.client.get(MONSTERS, {"is_active": "true"}).json()
        self.assertEqual(page["results"], [self.client.get(url).json()])
        response = self.client.get(url + "image/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), image)
        self.assertEqual(self.client.get(ITEMS).status_code, 403)
        for archived in (False, True):
            MonsterTemplate.objects.filter(pk=self.wolf.pk).update(is_active=False, is_archived=archived)
            for params in ({}, {"is_active": "false"}, {"is_archived": "true"}):
                self.assertEqual(self.client.get(MONSTERS, params).json(), {"count": 0, "results": []})
            self.assertEqual(self.client.get(url).status_code, 404)
            self.assertEqual(self.client.get(url + "image/").status_code, 404)
            self.assertEqual(self.admin_client.get(url).status_code, 200)
            params = {**PARAMS, "monsters": [{"monster_id": self.wolf.pk, "count": 1}]}
            self.assertEqual(self.client.post(GENERATE, params, content_type=JSON).status_code, 400)
            layout = {**DRAFT, "objects": [{"index": 1, "type": "MONSTER", "monster_id": self.wolf.pk}]}
            self.assertEqual(self.client.post(MAZES, layout, content_type=JSON).status_code, 400)
