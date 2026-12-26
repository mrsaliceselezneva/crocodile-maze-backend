from django.test import TestCase

from catalog.models import ItemTemplate, MonsterTemplate
from users.models import Role, User
from users.testing import bearer_client

from .models import Maze
from .routes import route
from .tests import GENERATE, JSON, MAZES


class StrongMonsterTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.admin = User.objects.create_user(username="editor", role=Role.objects.get(code="ADMIN"))
        cls.guard = MonsterTemplate.objects.create(
            name="Страж", health=7, defense=1, intelligence="STATIC", coins=1,
        )
        cls.scout = MonsterTemplate.objects.create(
            name="Дозорный", health=2, dexterity=5, radius=5, coins=1,
        )
        cls.weak = MonsterTemplate.objects.create(name="Слизень", health=2, coins=1, intelligence="STATIC")
        drop = ItemTemplate.objects.create(name="Зелье", category="CONSUMABLE")
        cls.mimic = MonsterTemplate.objects.create(
            name="Сундук", health=20, coins=1, kind="MIMIC", drop_item=drop,
        )
        cls.boss = MonsterTemplate.objects.create(
            name="Король", health=1, coins=1, points=1, intelligence="BOSS", intellect=10,
            drop_item=drop, radius=1,
        )

    def setUp(self):
        self.client = bearer_client(self.admin)

    def board(self, monster, cell, finish=8):
        # Единственный путь 0 → 1 → 2 → 5 → 4 → 3 → 6 → 7 → 8.
        return {
            "width": 3, "height": 3, "walls": [2, 2, 0, 0, 2, 2, 0, 0, 0], "status": "READY",
            "objects": [
                {"index": 0, "type": "START"}, {"index": finish, "type": "FINISH"},
                {"index": cell, "type": "MONSTER", "monster_id": monster.pk},
            ],
        }

    def test_strong_monsters_must_be_reachable_and_closer_to_the_exit_by_passages(self):
        for monster, cell, finish in (
            (self.guard, 5, 8),  # По прямой рядом с финишем, но через стену.
            (self.guard, 4, 8),  # Ровно середина.
            (self.guard, 8, 7),  # За финишем.
            (self.scout, 6, 8),  # Патруль достанет до первого шага.
            (self.boss, 1, 8),
        ):
            with self.subTest(monster=monster, cell=cell):
                reply = self.client.post(MAZES, self.board(monster, cell, finish), content_type=JSON)
                self.assertEqual(reply.status_code, 400)
                self.assertIn(monster.name, reply.json()["objects"][0])
        self.assertFalse(Maze.objects.exists())
        board = self.board(self.guard, 3)
        board["objects"].append({"index": 1, "type": "CHEST", "monster_id": self.mimic.pk})
        self.assertEqual(self.client.post(MAZES, board, content_type=JSON).status_code, 201)

    def test_unfinished_layout_and_current_attack_strength_on_publication(self):
        board = self.board(self.weak, 1)
        self.weak.attacks.create(effect="HEAL", speed=1, value=10)
        self.weak.attacks.create(effect="DEFENSE", speed=2, value=10)
        hit = self.weak.attacks.create(effect="FIRE", speed=1, value=2)
        draft = self.client.post(MAZES, {**board, "status": "DRAFT"}, content_type=JSON).json()
        url = f"{MAZES}{draft['id']}/"
        request = {**board, "revision": draft["revision"]}
        self.assertEqual(self.client.put(url, request, content_type=JSON).status_code, 400)
        self.assertEqual(self.client.get(url).json(), draft)
        hit.speed = 2
        hit.save()
        self.assertEqual(self.client.put(url, request, content_type=JSON).status_code, 200)

    def test_seeded_full_board_reserves_the_only_long_patrol_slot_first(self):
        params = {
            "width": 3, "height": 3, "min_path": 8, "seed": 117, "camps": 1, "merchants": 1,
            "monsters": [
                {"monster_id": self.weak.pk, "count": 1}, {"monster_id": self.guard.pk, "count": 2},
                {"monster_id": self.scout.pk, "count": 1},
            ],
            "mimics": [{"monster_id": self.mimic.pk, "count": 1}],
        }
        response = self.client.post(GENERATE, params, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content)
        board = response.json()
        self.assertEqual(self.client.post(GENERATE, params, content_type=JSON).json(), board)
        places = {obj["index"]: obj for obj in board["objects"]}
        self.assertEqual(len(places), 9)
        points = {obj["type"]: obj["index"] for obj in places.values()}
        path = route(3, board["walls"], points["START"], points["FINISH"])
        self.assertEqual([places[i]["monster_id"] for i in path[5:8]], [self.guard.pk] * 2 + [self.scout.pk])
        self.assertEqual(self.client.post(MAZES, {**board, "status": "READY"}, content_type=JSON).status_code, 201)

    def test_generation_never_falls_back_to_start_or_drops_a_monster(self):
        request = {
            "width": 3, "height": 3, "min_path": 8, "seed": 0,
            "monsters": [{"monster_id": self.guard.pk, "count": 4}],
        }
        reply = self.client.post(GENERATE, request, content_type=JSON)
        self.assertEqual(reply.status_code, 400)
        self.assertIn("не хватает клеток", reply.json()["monsters"][0])
        self.assertFalse(Maze.objects.exists())
