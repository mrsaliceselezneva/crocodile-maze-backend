from django.test import SimpleTestCase, TestCase

from expeditions.game_rules import DIRECTIONS, destination
from users.models import Role, User
from users.testing import bearer_client

from .generator import generate
from .models import Maze
from .routes import RIGHT, place_doors
from .services import shortest_path
from .tests import DRAFT, JSON, MAZES, READY


class DoorPlacementTests(SimpleTestCase):
    def test_start_gate_only_when_the_detour_for_its_key_preserves_the_saving(self):
        objects = [{"type": "START", "index": 0}, {"type": "FINISH", "index": 1}]
        # 0 → 3 → 0 → 1 короче обхода 0 → 3 → 4 → 5 → 2 → 1.
        [door] = place_doors(3, [0, 2, 0, 0, 0, 0], objects)
        self.assertEqual((door["a"], door["b"], door["key"]), (0, 1, 3))
        # При открытом проходе 4 → 1 обход занимает те же три шага.
        self.assertEqual(place_doors(3, [0] * 6, objects), [])

    def test_shortcuts_still_save_steps_after_collecting_every_key(self):
        # Из 0 в 21 по нижнему ряду. Обход любой двери по верхнему ряду стоит два шага.
        walls = [0] * 44
        objects = [{"type": "START", "index": 0}, {"type": "FINISH", "index": 21}]
        doors = place_doors(22, walls, objects)
        self.assertEqual(len({door["key"] for door in doors}), 3)
        for door in doors:
            a, b = door["a"], door["b"]
            self.assertTrue(0 < door["key"] <= a < b <= 21)
            self.assertEqual(b, a + 1)
            bypass = walls.copy()
            bypass[a] |= RIGHT
            self.assertEqual(shortest_path(22, 2, bypass, 0, 21), 23)

    def test_equal_routes_leave_a_gate_only_at_the_entrance_to_a_separate_zone(self):
        objects = [{"type": "START", "index": 0}, {"type": "FINISH", "index": 4}]
        # К финишу два равноценных пути. В клетки 2 и 5 можно попасть только через 1.
        [door] = place_doors(3, [0, 0, 0, 0, 1, 0], objects)
        self.assertEqual((door["a"], door["b"]), (1, 2))
        self.assertIn(door["key"], {1, 3})
        # За финишем искать ключи и закрывать зоны бесполезно.
        self.assertEqual(place_doors(3, [0, 1, 0, 0, 0, 0], objects), [])

    def test_door_cannot_guard_a_single_cell_even_if_it_is_the_finish(self):
        objects = [{"type": "START", "index": 0}, {"type": "FINISH", "index": 3}]
        self.assertEqual(place_doors(2, [2, 0, 1, 0], objects), [])
        objects = [{"type": "START", "index": 0}, {"type": "FINISH", "index": 4}]
        self.assertEqual(place_doors(3, [0, 0, 2, 0, 1, 0], objects), [])

    def test_full_size_corridor_needs_no_recursion(self):
        board = generate(width=200, height=200, min_path=39_999, seed=22)
        doors = place_doors(board["width"], board["walls"], board["objects"])
        self.assertEqual(len(doors), 3)

    def test_all_keys_reachable_before_their_own_door_without_visiting_finish(self):
        for seed in range(25):
            board = generate(width=9, height=8, min_path=24, camps=6, seed=seed)
            doors = place_doors(board["width"], board["walls"], board["objects"])
            self.assertEqual(len({d["symbol"] for d in doors}), 3)
            self.assertEqual(len({d["key"] for d in doors}), 3)
            maze = Maze(width=board["width"], walls=board["walls"])
            points = {p["type"]: p["index"] for p in board["objects"]}
            for idx, door in enumerate(doors):
                locked = [{d["a"], d["b"]} for d in doors[idx:]]
                queue = [points["START"]]
                for cell in queue:
                    for direction in DIRECTIONS:
                        target = destination(maze, cell, direction)
                        if target is None or target == points["FINISH"] or {cell, target} in locked:
                            continue
                        if target not in queue:
                            queue.append(target)
                self.assertIn(door["key"], queue[1:])
                self.assertIn(door["a"], queue)
                self.assertNotIn(door["b"], queue)


class DoorEditorTests(TestCase):
    def setUp(self):
        admin = User.objects.create_user(username="gatekeeper", role=Role.objects.get(code="ADMIN"))
        self.client = bearer_client(admin)

    def test_optional_stable_on_publish_and_copy_and_can_be_switched_off(self):
        ordinary = self.client.post(MAZES, READY, content_type=JSON).json()
        self.assertFalse(ordinary["doors_enabled"])
        self.assertEqual(ordinary["doors"], [])
        data = {**READY, "width": 4, "walls": [0] * 8, "doors_enabled": True,
                "objects": [{"type": "START", "index": 0}, {"type": "FINISH", "index": 3}]}
        draft = self.client.post(MAZES, {**data, "status": "DRAFT"}, content_type=JSON).json()
        self.assertEqual(len(draft["doors"]), 1)
        url = f"{MAZES}{draft['id']}/"
        ready = self.client.put(url, {**data, "revision": 1}, content_type=JSON).json()
        self.assertEqual(ready["doors"], draft["doors"])
        copy = self.client.post(url + "copy/", {"revision": 2}, content_type=JSON).json()
        self.assertEqual(self.client.get(f"{MAZES}{copy['id']}/").json()["doors"], draft["doors"])
        disabled = self.client.put(url, {**data, "revision": 2, "doors_enabled": False}, content_type=JSON)
        self.assertEqual(disabled.json()["doors"], [])

    def test_equal_bypasses_and_no_separate_zone_do_not_produce_cosmetic_doors(self):
        data = {**READY, "doors_enabled": True}
        draft = self.client.post(MAZES, {**data, "status": "DRAFT"}, content_type=JSON).json()
        self.assertEqual(draft["doors"], [])
        rejected = self.client.post(MAZES, data, content_type=JSON)
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("doors_enabled", rejected.json())

    def test_draft_can_be_incomplete_but_cannot_publish_key_beyond_finish(self):
        data = {**DRAFT, "doors_enabled": True, "walls": [2, 0, 0, 0, 0, 0],
                "objects": [{"type": "START", "index": 0}, {"type": "FINISH", "index": 1}]}
        self.assertEqual(self.client.post(MAZES, data, content_type=JSON).status_code, 201)
        rejected = self.client.post(MAZES, {**data, "status": "READY"}, content_type=JSON)
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("doors_enabled", rejected.json())
        self.assertEqual(self.client.post(MAZES, {**READY, "doors": []}, content_type=JSON).status_code, 400)
        self.assertEqual(self.client.post(MAZES, {**READY, "doors_enabled": "1"}, content_type=JSON).status_code, 400)
