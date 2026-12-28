from typing import Any

from django.db import connection
from django.test import Client, SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from drf_spectacular.generators import SchemaGenerator

from catalog.models import ItemTemplate, MonsterTemplate
from users.models import Role, User
from users.testing import bearer_client

from .models import Maze, MazeStatus
from .services import shortest_path

MAZES = "/api/admin/mazes/"
GENERATE = MAZES + "generate/"
JSON = "application/json"
START = {"index": 0, "type": "START"}
FINISH = {"index": 5, "type": "FINISH"}
DRAFT = {"width": 3, "height": 2, "walls": [0] * 6, "objects": [], "status": "DRAFT"}
READY = {**DRAFT, "objects": [START, FINISH], "status": "READY"}
PARAMS = {"width": 3, "height": 2, "min_path": 5}


class MazeApiTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        cls.wolf = MonsterTemplate.objects.create(name="Волк", health=5, coins=1)
        cls.monster = {"type": "MONSTER", "monster_id": cls.wolf.pk}
        cls.potion = ItemTemplate.objects.create(name="Зелье", category="CONSUMABLE")
        cls.mimic = MonsterTemplate.objects.create(
            name="Мимик", health=7, coins=1, kind="MIMIC", drop_item=cls.potion
        )
        cls.chest = {"type": "CHEST", "monster_id": cls.mimic.pk}

    def setUp(self) -> None:
        self.client = bearer_client(self.admin)

    def create(self, data: dict[str, Any]) -> dict[str, Any]:
        response = self.client.post(MAZES, data, content_type=JSON)
        self.assertEqual(response.status_code, 201, response.content[:500])
        return response.json()

    def test_anonymous_guests_and_students_cannot_access_maze_management(self) -> None:
        pk = self.create(DRAFT)["id"]
        clients = [(Client(), 401)]
        for code in ("GUEST", "STUDENT"):
            user = User.objects.create_user(username=code, role=Role.objects.get(code=code))
            clients.append((bearer_client(user), 403))
        for url, methods in (
            (MAZES, ("GET", "POST")),
            (f"{MAZES}{pk}/", ("GET", "PUT", "DELETE")),
            (f"{MAZES}{pk}/copy/", ("POST",)),
            (f"{MAZES}{pk}/rename/", ("POST",)),
            (GENERATE, ("POST",)),
        ):
            for method in methods:
                for client, expected in clients:
                    with self.subTest(method=method, url=url, expected=expected):
                        self.assertEqual(client.generic(method, url).status_code, expected)
        self.assertEqual(Maze.objects.count(), 1)

    def test_manual_draft_reopens_and_becomes_ready(self) -> None:
        empty = self.create(DRAFT)
        self.assertEqual(empty["revision"], 1)
        self.assertEqual(empty["name"], "")
        self.assertEqual(empty["code"], f"MZ-{empty['id']:04d}")
        self.assertIsNone(empty["path_length"])
        self.assertEqual(empty["generation"], "MANUAL")
        self.assertIsNone(empty["min_path"])
        url = f"{MAZES}{empty['id']}/"
        self.assertEqual(self.client.get(url).json(), empty)
        update = {
            **READY, "revision": 1,
            "objects": [
                START, FINISH, {"index": 1, "type": "CAMP"}, {**self.chest, "index": 2},
                {"index": 3, "type": "MERCHANT"}, {**self.monster, "index": 4},
            ],
        }
        changed = self.client.put(url, update, content_type=JSON)
        self.assertEqual(changed.status_code, 200, changed.content)
        detail = changed.json()
        self.assertEqual(detail["id"], empty["id"])
        self.assertEqual(detail["revision"], 2)
        self.assertEqual(detail["status"], "READY")
        self.assertEqual(detail["path_length"], 3)
        self.assertEqual((detail["camps"], detail["chests"], detail["merchants"]), (1, 1, 1))
        self.assertEqual(
            detail["monsters"], [{"monster_id": self.wolf.pk, "name": "Волк", "count": 1}]
        )
        self.assertEqual(
            detail["mimics"], [{"monster_id": self.mimic.pk, "name": "Мимик", "count": 1}]
        )
        self.assertEqual(detail["objects"], update["objects"])
        self.assertEqual(self.client.get(url).json(), detail)

    def test_draft_only_may_have_a_missing_or_blocked_path(self) -> None:
        for changes in (
            {"objects": [START]},
            {"objects": [FINISH]},
            {"walls": [3, 0, 0, 0, 0, 0]},
            {"walls": [0, 0, 2, 0, 1, 0]},
        ):
            with self.subTest(changes=changes):
                draft = self.create({**READY, **changes, "status": "DRAFT"})
                self.assertIsNone(draft["path_length"])
                invalid = self.client.post(MAZES, {**READY, **changes}, content_type=JSON)
                self.assertEqual(invalid.status_code, 400)
        self.assertEqual(Maze.objects.count(), 4)

    def test_rejects_bad_dimensions_masks_objects_and_metadata_even_in_drafts(self) -> None:
        for changes in (
            {"width": 1}, {"width": 201}, {"height": 1}, {"height": 201},
            {"width": "3"}, {"height": 2.0}, {"revision": 1}, {"status": "IN_USE"},
            {"status": "OTHER"}, {"path_length": 3}, {"id": 8},
            {"walls": [0]}, {"walls": [0] * 7}, {"walls": [False] * 6},
            {"walls": [4, 0, 0, 0, 0, 0]}, {"walls": [0, 0, 1, 0, 0, 0]},
            {"walls": [0, 0, 0, 0, 2, 0]}, {"walls": [-1, 0, 0, 0, 0, 0]},
            {"objects": [START, {**START, "index": 1}]},
            {"objects": [FINISH, {**FINISH, "index": 1}]},
            {"objects": [START, {"index": 0, "type": "CAMP"}]},
            {"objects": [{**START, "index": 6}]}, {"objects": [{**START, "index": -1}]},
            {"objects": [{**START, "index": False}]}, {"objects": [{"type": "TRAP", "index": 0}]},
            {"objects": [{**START, "monster_id": self.wolf.pk}]},
            {"objects": [{"type": "MONSTER", "index": 2}]},
            {"objects": [{**self.monster, "index": 2, "monster_id": 2**63}]},
            {"generation": "FULL"}, {"generation": "QUICK", "min_path": 6},
            {"generation": "MANUAL", "min_path": 2}, {"generation": "OTHER"},
        ):
            with self.subTest(changes=changes):
                response = self.client.post(MAZES, {**DRAFT, **changes}, content_type=JSON)
                self.assertEqual(response.status_code, 400, response.content[:300])
        self.assertFalse(Maze.objects.exists())

    def test_draft_update_preserves_dimensions_prevents_lost_updates_and_recounts(self) -> None:
        monsters = [{**self.monster, "index": i} for i in (0, 1)]
        original = self.create({**DRAFT, "objects": monsters})
        self.assertEqual(original["monsters"][0]["count"], 2)
        url = f"{MAZES}{original['id']}/"
        self.assertEqual(self.client.patch(url, {}, content_type=JSON).status_code, 405)
        self.assertEqual(self.client.put(url, DRAFT, content_type=JSON).status_code, 400)
        update = {**DRAFT, "revision": 1}
        resized = {**update, "width": 2, "height": 3}
        self.assertEqual(self.client.put(url, resized, content_type=JSON).status_code, 400)
        changed = self.client.put(url, update, content_type=JSON)
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.json()["monsters"], [])
        stale = self.client.put(url, {**update, "objects": [START]}, content_type=JSON)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.get(url).json(), changed.json())

    def test_ready_can_be_updated_and_returned_to_draft_without_a_copy(self) -> None:
        original = self.create(READY)
        url = f"{MAZES}{original['id']}/"
        update = {**READY, "revision": 1, "objects": [START, {**FINISH, "index": 1}]}
        result = self.client.put(url, update, content_type=JSON)
        self.assertEqual(result.status_code, 200, result.content)
        changed = result.json()
        self.assertEqual(changed["id"], original["id"])
        self.assertEqual(changed["code"], original["code"])
        self.assertEqual(changed["status"], "READY")
        self.assertEqual(changed["revision"], 2)
        self.assertEqual(changed["path_length"], 1)
        self.assertEqual(self.client.get(url).json(), changed)

        stale = self.client.put(url, {**DRAFT, "revision": 1}, content_type=JSON)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.get(url).json(), changed)
        result = self.client.put(url, {**DRAFT, "revision": 2}, content_type=JSON)
        self.assertEqual(result.status_code, 200, result.content)
        draft = result.json()
        self.assertEqual(draft["id"], original["id"])
        self.assertEqual(draft["code"], original["code"])
        self.assertEqual(draft["status"], "DRAFT")
        self.assertEqual(draft["revision"], 3)
        self.assertIsNone(draft["path_length"])
        self.assertEqual(self.client.get(url).json(), draft)
        self.assertEqual(Maze.objects.count(), 1)

    def test_invalid_ready_updates_preserve_the_saved_map_and_revision(self) -> None:
        original = self.create(READY)
        url = f"{MAZES}{original['id']}/"
        for changes in (
            {"objects": [START]}, {"walls": [3, 0, 0, 0, 0, 0]},
            {"width": 2, "height": 3}, {"status": "IN_USE"},
        ):
            with self.subTest(changes=changes):
                data = {**READY, "revision": 1, **changes}
                result = self.client.put(url, data, content_type=JSON)
                self.assertEqual(result.status_code, 400)
                self.assertEqual(self.client.get(url).json(), original)

    def test_in_use_cannot_be_edited_or_deleted(self) -> None:
        pk = self.create(READY)["id"]
        url = f"{MAZES}{pk}/"
        Maze.objects.filter(pk=pk).update(status=MazeStatus.IN_USE)
        for data in (DRAFT, READY):
            result = self.client.put(url, {**data, "revision": 1}, content_type=JSON)
            self.assertEqual(result.status_code, 409)
        self.assertEqual(self.client.delete(url).status_code, 409)
        self.assertEqual(self.client.delete(url + "?revision=1").status_code, 409)
        self.assertEqual(self.client.get(url).json()["status"], "IN_USE")
        Maze.objects.filter(pk=pk).update(status=MazeStatus.READY)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.get(url).status_code, 404)
        draft = self.create(DRAFT)
        self.assertEqual(self.client.delete(f"{MAZES}{draft['id']}/").status_code, 204)

    def test_copy_in_use_requires_current_revision_and_leaves_source_untouched(self) -> None:
        original = self.create({
            **READY, "objects": [START, FINISH, {**self.monster, "index": 2}],
            "generation": "FULL", "min_path": 3,
        })
        url = f"{MAZES}{original['id']}/"
        Maze.objects.filter(pk=original["id"]).update(status=MazeStatus.IN_USE, revision=2)
        source = {**original, "status": "IN_USE", "revision": 2}

        stale = self.client.post(url + "copy/", {"revision": 1}, content_type=JSON)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(Maze.objects.count(), 1)

        result = self.client.post(url + "copy/", {"revision": 2}, content_type=JSON)
        self.assertEqual(result.status_code, 201, result.content)
        row = result.json()
        self.assertNotEqual(row["id"], source["id"])
        self.assertNotEqual(row["code"], source["code"])
        self.assertEqual(row["status"], "DRAFT")
        self.assertEqual(row["revision"], 1)
        copy_url = f"{MAZES}{row['id']}/"
        expected = {**original, "id": row["id"], "code": row["code"], "status": "DRAFT"}
        self.assertEqual(self.client.get(copy_url).json(), expected)
        self.assertEqual(self.client.get(url).json(), source)

        edited = self.client.put(copy_url, {**DRAFT, "revision": 1}, content_type=JSON)
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(self.client.get(url).json(), source)

    def test_copy_ready_preserves_saved_layout_and_archived_links_in_a_new_draft(self) -> None:
        source = self.create(DRAFT)
        url = f"{MAZES}{source['id']}/"
        update = {
            **READY, "revision": 1, "generation": "FULL", "min_path": 4,
            "walls": [1, 0, 0, 0, 0, 0],
            "objects": [
                START, FINISH, {"index": 1, "type": "CAMP"}, {**self.chest, "index": 2},
                {**self.monster, "index": 3}, {**self.monster, "index": 4},
            ],
        }
        original = self.client.put(url, update, content_type=JSON).json()
        MonsterTemplate.objects.filter(pk=self.wolf.pk).update(is_active=False, is_archived=True)
        result = self.client.post(url + "copy/", {"revision": 2}, content_type=JSON)
        self.assertEqual(result.status_code, 201, result.content)
        row = result.json()
        self.assertNotEqual(row["id"], source["id"])
        self.assertNotEqual(row["code"], source["code"])
        self.assertEqual(row, self.client.get(MAZES).json()["results"][0])
        copy_url = f"{MAZES}{row['id']}/"
        expected = {
            **original, "id": row["id"], "code": row["code"], "status": "DRAFT", "revision": 1,
        }
        self.assertEqual(self.client.get(copy_url).json(), expected)

        # Обычный PUT требует заменить архивный шаблон, даже если его скопировали.
        denied = self.client.put(copy_url, update, content_type=JSON)
        self.assertEqual(denied.status_code, 400)
        self.assertIn("objects", denied.json())
        self.assertEqual(self.client.get(copy_url).json(), expected)
        edited = self.client.put(copy_url, {**DRAFT, "revision": 1}, content_type=JSON)
        self.assertEqual(edited.status_code, 200)
        self.assertEqual(edited.json()["monsters"], [])
        self.assertEqual(self.client.get(url).json(), original)

    def test_copy_incomplete_draft_survives_source_deletion(self) -> None:
        original = self.create({**DRAFT, "objects": [START, {**self.monster, "index": 3}]})
        url = f"{MAZES}{original['id']}/"
        response = self.client.post(url + "copy/", {"revision": 1}, content_type=JSON)
        self.assertEqual(response.status_code, 201)
        row = response.json()
        self.assertEqual(self.client.delete(url + "?revision=1").status_code, 204)
        copy = self.client.get(f"{MAZES}{row['id']}/").json()
        self.assertEqual(copy, {**original, "id": row["id"], "code": row["code"]})
        self.assertEqual(Maze.objects.count(), 1)

    def test_copy_and_delete_reject_stale_or_invalid_revision_without_side_effects(self) -> None:
        url = f"{MAZES}{self.create(DRAFT)['id']}/"
        changed = self.client.put(url, {**READY, "revision": 1}, content_type=JSON).json()
        stale = self.client.post(url + "copy/", {"revision": 1}, content_type=JSON)
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.client.delete(url + "?revision=1").status_code, 409)
        for data in ({}, {"revision": "2"}, {"revision": True}, {"revision": 0},
                     {"revision": 2, "status": "READY"}):
            result = self.client.post(url + "copy/", data, content_type=JSON)
            self.assertEqual(result.status_code, 400)
        for revision in ("", "0", "2.0", "invalid"):
            self.assertEqual(self.client.delete(url + "?revision=" + revision).status_code, 400)
        self.assertEqual(self.client.get(url).json(), changed)
        self.assertEqual(Maze.objects.count(), 1)
        self.assertEqual(self.client.delete(url + "?revision=2").status_code, 204)

    def test_generation_is_repeatable_and_saves_only_after_editing(self) -> None:
        old = self.create(READY)
        request = {
            **PARAMS, "seed": 22, "merchants": 1, "camps": 1,
            "mimics": [{"monster_id": self.mimic.pk, "count": 1}],
            "monsters": [{"monster_id": self.wolf.pk, "count": 1}],
        }
        response = self.client.post(GENERATE, request, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()
        self.assertEqual(set(data), {"width", "height", "walls", "objects"})
        self.assertEqual(len(data["objects"]), 6)
        self.assertEqual(data, self.client.post(GENERATE, request, content_type=JSON).json())
        self.assertEqual(Maze.objects.count(), 1)
        self.assertEqual(self.client.get(f"{MAZES}{old['id']}/").json(), old)
        # После генерации редактор может открыть проходы и сократить фактический путь.
        data["walls"] = [0] * 6
        data["objects"] = [START, FINISH]
        saved = self.create({**data, "generation": "FULL", "min_path": 5, "status": "READY"})
        self.assertEqual((saved["generation"], saved["min_path"]), ("FULL", 5))
        self.assertEqual(saved["path_length"], 3)
        self.assertEqual(self.client.get(f"{MAZES}{saved['id']}/").json(), saved)
        self.assertEqual(Maze.objects.count(), 2)

    def test_generation_rejects_invalid_input_without_saving(self) -> None:
        monster = {"monster_id": self.wolf.pk, "count": 1}
        mimic = {"monster_id": self.mimic.pk, "count": 1}
        for changes in (
            {"chests": 1}, {"monsters": [mimic]}, {"mimics": [monster]},
            {"mimics": [mimic, mimic]}, {"mimics": [{**mimic, "count": 0}]},
            {"mimics": [mimic], "monsters": [monster], "camps": 3},
            {"width": 1}, {"height": 201}, {"min_path": 6}, {"min_path": 0},
            {"seed": -1}, {"seed": 2**32}, {"camps": -1}, {"chests": False},
            {"merchants": 4, "monsters": [monster]}, {"monsters": [monster, monster]},
            {"monsters": [{**monster, "count": 0}]}, {"monsters": [{**monster, "count": "1"}]},
            {"monsters": [{**monster, "monster_id": False}]}, {"status": "READY"},
        ):
            with self.subTest(changes=changes):
                response = self.client.post(GENERATE, {**PARAMS, **changes}, content_type=JSON)
                self.assertEqual(response.status_code, 400)
        self.assertFalse(Maze.objects.exists())

    def test_generate_and_save_multiple_mimic_types_without_counting_them_as_monsters(self) -> None:
        second = MonsterTemplate.objects.create(
            name="Золотой мимик", health=8, coins=2, kind="MIMIC",
            drop_item=self.potion,
        )
        params = {
            **PARAMS, "chests": 0, "monsters": [{"monster_id": self.wolf.pk, "count": 1}],
            "mimics": [{"monster_id": self.mimic.pk, "count": 2}, {"monster_id": second.pk, "count": 1}],
        }
        result = self.client.post(GENERATE, params, content_type=JSON)
        self.assertEqual(result.status_code, 200, result.content)
        data = result.json()
        self.assertEqual(len({obj["index"] for obj in data["objects"]}), 6)
        ids = [obj["monster_id"] for obj in data["objects"] if obj["type"] == "CHEST"]
        self.assertCountEqual(ids, [self.mimic.pk, self.mimic.pk, second.pk])
        saved = self.create({**data, "generation": "FULL", "min_path": 5, "status": "READY"})
        for row in (saved, self.client.get(MAZES).json()["results"][0]):
            self.assertEqual(row["chests"], 3)
            self.assertEqual(row["monsters"], [
                {"monster_id": self.wolf.pk, "name": self.wolf.name, "count": 1}
            ])
            self.assertEqual(row["mimics"], [
                {"monster_id": self.mimic.pk, "name": self.mimic.name, "count": 2},
                {"monster_id": second.pk, "name": second.name, "count": 1},
            ])
        remove = f"/api/admin/monsters/{second.pk}/permanent/"
        self.assertEqual(self.client.delete(remove).status_code, 409)

    def test_chest_requires_an_active_mimic_and_monster_requires_an_ordinary_template(self) -> None:
        for obj in (
            {"type": "CHEST"}, {"type": "CHEST", "monster_id": self.wolf.pk},
            {"type": "MONSTER", "monster_id": self.mimic.pk},
            {"type": "CHEST", "monster_id": None}, {"type": "CHEST", "monster_id": 2**62},
            {"type": "CAMP", "monster_id": self.mimic.pk},
        ):
            with self.subTest(obj=obj):
                draft = {**DRAFT, "objects": [{**obj, "index": 0}]}
                self.assertEqual(self.client.post(MAZES, draft, content_type=JSON).status_code, 400)
        for archived in (False, True):
            MonsterTemplate.objects.filter(pk=self.mimic.pk).update(is_active=False, is_archived=archived)
            draft = {**DRAFT, "objects": [{**self.chest, "index": 0}]}
            params = {**PARAMS, "mimics": [{"monster_id": self.mimic.pk, "count": 1}]}
            for path, data in ((MAZES, draft), (GENERATE, params)):
                self.assertEqual(self.client.post(path, data, content_type=JSON).status_code, 400)
        self.assertFalse(Maze.objects.exists())

    def test_old_chest_stays_unassigned_until_selected_even_in_a_copy(self) -> None:
        pk = self.create(DRAFT)["id"]
        legacy = [{"type": "CHEST", "index": 1}]
        Maze.objects.filter(pk=pk).update(placements=legacy, chests=1)
        url = f"{MAZES}{pk}/"
        old = self.client.get(url).json()
        self.assertEqual(old["objects"], legacy)
        self.assertEqual(old["mimics"], [])
        self.assertEqual(old["chests"], 1)
        result = self.client.post(url + "copy/", {"revision": 1}, content_type=JSON)
        self.assertEqual(result.status_code, 201)
        row = result.json()
        self.assertEqual(row["mimics"], [])
        self.assertEqual(row["chests"], 1)
        copy_url = f"{MAZES}{row['id']}/"
        self.assertEqual(self.client.get(copy_url).json()["objects"], legacy)

        data = {**DRAFT, "revision": 1, "objects": legacy}
        self.assertEqual(self.client.put(copy_url, data, content_type=JSON).status_code, 400)
        data["objects"] = [{**self.chest, "index": 1}]
        changed = self.client.put(copy_url, data, content_type=JSON)
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(changed.json()["chests"], 1)
        self.assertEqual(changed.json()["mimics"][0]["monster_id"], self.mimic.pk)
        self.assertEqual(self.client.get(url).json(), old)

    def test_read_uses_current_template_type_without_rewriting_old_or_changed_layouts(self) -> None:
        chest = {**self.chest, "index": 1}
        old_monster = {**chest, "type": "MONSTER"}
        pk = self.create({**DRAFT, "objects": [chest]})["id"]
        url = f"{MAZES}{pk}/"
        Maze.objects.filter(pk=pk).update(placements=[old_monster])
        for obj, raw, expected_count in ((chest, old_monster, 1), (old_monster, chest, 0)):
            if not expected_count:
                MonsterTemplate.objects.filter(pk=self.mimic.pk).update(
                    kind="MONSTER", drop_item=None
                )
                Maze.objects.filter(pk=pk).update(placements=[chest])
            detail = self.client.get(url).json()
            self.assertEqual(detail["objects"], [obj])
            for row in (detail, self.client.get(MAZES).json()["results"][0]):
                self.assertEqual(row["chests"], expected_count)
                self.assertEqual(len(row["mimics"]), expected_count)
                self.assertEqual(len(row["monsters"]), 1 - expected_count)
            self.assertEqual(Maze.objects.get(pk=pk).placements, [raw])

    def test_catalog_links_protect_monsters_and_require_active_templates(self) -> None:
        saved = self.create({**DRAFT, "objects": [{**self.monster, "index": 0}]})
        remove = f"/api/admin/monsters/{self.wolf.pk}/permanent/"
        self.assertEqual(self.client.delete(remove).status_code, 409)
        MonsterTemplate.objects.filter(pk=self.wolf.pk).update(is_active=False)
        archived = MonsterTemplate.objects.create(
            name="Гоблин", is_archived=True, is_active=False, health=2, coins=5
        )
        for monster_id in (self.wolf.pk, archived.pk, 2**62):
            obj = {"type": "MONSTER", "index": 0, "monster_id": monster_id}
            params = {**PARAMS, "monsters": [{"monster_id": monster_id, "count": 1}]}
            for path, data in ((MAZES, {**DRAFT, "objects": [obj]}), (GENERATE, params)):
                self.assertEqual(self.client.post(path, data, content_type=JSON).status_code, 400)
        url = f"{MAZES}{saved['id']}/"
        self.assertEqual(self.client.get(url).json(), saved)
        self.assertEqual(self.client.delete(url).status_code, 204)
        self.assertEqual(self.client.delete(remove).status_code, 204)

    def test_catalog_filter_order_page_and_summary_without_grid(self) -> None:
        first = self.create({**DRAFT, "objects": [{**self.monster, "index": 0}]})
        second = self.create(READY)
        third = self.create(READY)
        Maze.objects.filter(pk=third["id"]).update(status=MazeStatus.IN_USE)
        query = {"page_size": 1, "page": 2, "status": "DRAFT,READY"}
        with CaptureQueriesContext(connection) as queries:
            page = self.client.get(MAZES, query).json()
        self.assertEqual(page["count"], 2)
        self.assertEqual(page["results"], [
            {k: v for k, v in first.items() if k not in {"walls", "objects", "generation", "min_path", "doors"}}
        ])
        for row in queries.captured_queries:
            self.assertNotIn('"maze_maze"."walls"', row["sql"])
            self.assertNotIn('"maze_maze"."placements"', row["sql"])
        all_rows = self.client.get(MAZES, {"page_size": 20, "status": ""}).json()
        self.assertEqual(all_rows["count"], 3)
        self.assertEqual(all_rows["results"][0]["status"], "IN_USE")
        found = self.client.get(MAZES, {"search": second["code"]}).json()
        self.assertEqual(found["results"][0]["id"], second["id"])
        for invalid in ({"ordering": "bad"}, {"status": "BAD"}, {"page_size": 101}, {"page": 0}):
            self.assertEqual(self.client.get(MAZES, invalid).status_code, 400)

    def test_largest_grid_round_trip(self) -> None:
        # Длинный ID и заполненное поле дают тело свыше стандартных 2,5 МиБ Django.
        monster = MonsterTemplate.objects.create(pk=2**53 - 1, name="Страж", health=7, coins=1)
        data = {
            "width": 200, "height": 200, "min_path": 39999, "seed": 1,
            "monsters": [{"monster_id": monster.pk, "count": 39998}],
        }
        response = self.client.post(GENERATE, data, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content[:300])
        saved = self.create({
            **response.json(), "generation": "FULL", "min_path": 39999, "status": "READY",
        })
        self.assertEqual(saved["monsters"][0]["count"], 39998)
        self.assertEqual(saved["path_length"], 39999)
        self.assertEqual(self.client.get(f"{MAZES}{saved['id']}/").json(), saved)

    def test_schema_has_distinct_read_write_and_generation_contracts(self) -> None:
        schema = SchemaGenerator().get_schema(public=True)
        assert schema is not None
        paths = schema["paths"]
        self.assertEqual(set(paths[MAZES + "{id}/"]), {"get", "put", "delete"})
        self.assertEqual(set(paths[GENERATE]), {"post"})
        models = schema["components"]["schemas"]
        copy = paths[MAZES + "{id}/copy/"]["post"]
        self.assertEqual(models["MazeRevision"]["required"], ["revision"])
        response = copy["responses"]["201"]["content"]["application/json"]["schema"]
        self.assertEqual(response["$ref"], "#/components/schemas/MazeRow")
        delete = paths[MAZES + "{id}/"]["delete"]
        revision = next(p for p in delete["parameters"] if p["name"] == "revision")
        self.assertEqual(revision["in"], "query")
        self.assertFalse(revision.get("required", False))
        self.assertNotIn("revision", models["MazeCreate"]["properties"])
        self.assertIn("revision", models["MazeUpdate"]["required"])
        self.assertEqual(models["MazeWriteStatusEnum"]["enum"], ["DRAFT", "READY"])
        self.assertIn("mimics", models["MazeGenerate"]["properties"])
        self.assertEqual(models["MazeGenerate"]["properties"]["chests"]["maximum"], 0)
        for model in ("MazeRow", "MazeDetail"):
            self.assertIn("mimics", models[model]["required"])
            self.assertIn("can_edit", models[model]["required"])
            self.assertTrue(models[model]["properties"]["can_edit"]["readOnly"])
            self.assertTrue(models[model]["properties"]["creator"]["readOnly"])
        self.assertNotIn("objects", models["MazeRow"]["properties"])
        self.assertEqual(set(models["MazeLayout"]["required"]), {"width", "height", "walls", "objects"})


class PathTests(SimpleTestCase):
    def test_masks_are_symmetric_and_rows_never_wrap(self) -> None:
        walls = [1, 0, 0, 0, 0, 0]
        self.assertEqual(shortest_path(3, 2, walls, 0, 1), 3)
        self.assertEqual(shortest_path(3, 2, walls, 1, 0), 3)
        self.assertEqual(shortest_path(3, 2, [0] * 6, 2, 3), 3)
        for start, finish in ((0, 2), (2, 0)):
            self.assertIsNone(shortest_path(2, 2, [3, 0, 0, 0], start, finish))
