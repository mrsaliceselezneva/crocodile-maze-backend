from django.test import Client, TestCase

from catalog.models import ItemTemplate, MonsterTemplate
from users.models import Role, User
from users.testing import bearer_client

from .models import Maze
from .tests import JSON, MAZES, START

POPULATE = MAZES + "populate/"
# Единственный путь 0 → 1 → 2 → 5 → 4 → 3 → 6 → 7 → 8.
CORRIDOR = {
    "width": 3, "height": 3, "walls": [2, 2, 0, 0, 2, 2, 0, 0, 0],
    "objects": [START, {"type": "FINISH", "index": 8}],
}


class PopulateMazeTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(username="admin", role=Role.objects.get(code="ADMIN"))
        cls.teacher = User.objects.create_user(username="teacher", role=Role.objects.get(code="TEACHER"))
        cls.scout = MonsterTemplate.objects.create(name="Дозорный", health=8, radius=5, coins=1)
        cls.wolf = MonsterTemplate.objects.create(name="Волк", health=3, coins=1)
        drop = ItemTemplate.objects.create(name="Зелье", category="CONSUMABLE")
        cls.mimic = MonsterTemplate.objects.create(
            name="Сундук", health=10, coins=1, kind="MIMIC", drop_item=drop,
        )

    def setUp(self):
        self.client = bearer_client(self.teacher)

    def test_only_editors_can_preview(self):
        body = {**CORRIDOR, "camps": 1}
        self.assertEqual(Client().post(POPULATE, body, content_type=JSON).status_code, 401)
        for code in ("STUDENT", "GUEST"):
            user = User.objects.create_user(username=code, role=Role.objects.get(code=code))
            self.assertEqual(bearer_client(user).post(POPULATE, body, content_type=JSON).status_code, 403)

    def test_seeded_preview_returns_only_new_objects_and_reserves_patrol_cell(self):
        body = {
            **CORRIDOR, "objects": [*CORRIDOR["objects"], {"type": "CAMP", "index": 3}],
            "keys": [6], "seed": 14, "camps": 1, "merchants": 1,
            "monsters": [{"monster_id": self.scout.pk, "count": 1}],
            "mimics": [{"monster_id": self.mimic.pk, "count": 2}],
        }
        response = self.client.post(POPULATE, body, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content)
        preview = response.json()
        self.assertEqual(set(preview), {"objects"})
        self.assertEqual(bearer_client(self.admin).post(POPULATE, body, content_type=JSON).json(), preview)
        added = preview["objects"]
        self.assertCountEqual([p["index"] for p in added], [1, 2, 5, 4, 7])
        self.assertIn({"type": "MONSTER", "monster_id": self.scout.pk, "index": 7}, added)
        self.assertCountEqual(
            [(p["type"], p.get("monster_id")) for p in added],
            [("CAMP", None), ("MERCHANT", None), ("MONSTER", self.scout.pk)] + [("CHEST", self.mimic.pk)] * 2,
        )
        self.assertFalse(Maze.objects.exists())

    def test_strong_monster_cannot_displace_an_object_or_a_key(self):
        for reserved in (
            {"keys": [7]}, {"objects": [*CORRIDOR["objects"], {"type": "MERCHANT", "index": 7}]},
        ):
            with self.subTest(reserved=reserved):
                body = {
                    **CORRIDOR, **reserved, "camps": 1,
                    "monsters": [{"monster_id": self.scout.pk, "count": 1}],
                }
                response = self.client.post(POPULATE, body, content_type=JSON)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertIn("monsters", response.json())
        self.assertFalse(Maze.objects.exists())

    def test_capacity_excludes_disconnected_rooms_and_cells_beyond_finish(self):
        # Верхний ряд изолирован, а в клетку 3 можно попасть только через финиш.
        body = {
            "width": 4, "height": 2, "walls": [2, 2, 2, 2, 0, 0, 0, 0],
            "objects": [START, {"type": "FINISH", "index": 2}], "camps": 1,
        }
        response = self.client.post(POPULATE, body, content_type=JSON)
        self.assertEqual(response.json(), {"objects": [{"type": "CAMP", "index": 1}]})
        overflow = self.client.post(POPULATE, {**body, "merchants": 1}, content_type=JSON)
        self.assertEqual(overflow.status_code, 400, overflow.content)
        self.assertFalse(Maze.objects.exists())

    def test_requires_a_path_valid_templates_keys_and_nonempty_additions(self):
        wolf = {"monster_id": self.wolf.pk, "count": 1}
        for changes in (
            {"objects": [START]}, {"walls": [3, *CORRIDOR["walls"][1:]]},
            {"keys": [9]}, {"keys": [1, 2, 3, 4]}, {"camps": 0},
            {"monsters": [wolf, wolf]}, {"mimics": [wolf]},
            {"monsters": [{"monster_id": self.mimic.pk, "count": 1}]},
        ):
            with self.subTest(changes=changes):
                response = self.client.post(POPULATE, {**CORRIDOR, "camps": 1, **changes}, content_type=JSON)
                self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(Maze.objects.exists())

    def test_only_explicit_save_changes_ready_map_and_keeps_doors_and_placements(self):
        layout = {
            "width": 22, "height": 2, "walls": [0] * 44,
            "objects": [
                START, {"type": "FINISH", "index": 21}, {"type": "CAMP", "index": 29},
                {"type": "CHEST", "index": 30, "monster_id": self.mimic.pk},
            ],
        }
        ready = {**layout, "status": "READY", "doors_enabled": True}
        original = self.client.post(MAZES, ready, content_type=JSON).json()
        url = f"{MAZES}{original['id']}/"
        keys = [door["key"] for door in original["doors"]]
        self.assertEqual(len(keys), 3)
        body = {
            **layout, "keys": keys, "camps": 1, "merchants": 1,
            "monsters": [{"monster_id": self.wolf.pk, "count": 2}],
            "mimics": [{"monster_id": self.mimic.pk, "count": 2}],
        }
        # Свободно 37 клеток после вычета четырёх объектов и трёх ключей. Запрашиваем 38.
        overflow = self.client.post(POPULATE, {**body, "camps": 33}, content_type=JSON)
        self.assertEqual(overflow.status_code, 400, overflow.content)
        response = self.client.post(POPULATE, body, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.get(url).json(), original)
        update = {**ready, "revision": 1, "objects": layout["objects"] + response.json()["objects"]}
        saved = self.client.put(url, update, content_type=JSON)
        self.assertEqual(saved.status_code, 200, saved.content)
        changed = saved.json()
        self.assertEqual(changed["revision"], 2)
        self.assertEqual(changed["objects"], update["objects"])
        self.assertEqual(changed["walls"], layout["walls"])
        self.assertEqual(changed["doors"], original["doors"])
        self.assertEqual((changed["camps"], changed["merchants"], changed["chests"]), (2, 1, 3))
        self.assertEqual(changed["monsters"][0]["count"], 2)
        self.assertEqual(self.client.put(url, update, content_type=JSON).status_code, 409)
        self.assertEqual(self.client.get(url).json(), changed)
        self.assertEqual(Maze.objects.count(), 1)
