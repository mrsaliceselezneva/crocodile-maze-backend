from django.test import SimpleTestCase, TestCase

from expeditions.game_rules import DIRECTIONS, destination
from users.models import Role, User
from users.testing import bearer_client

from .generator import generate
from .models import Maze
from .routes import place_doors
from .tests import DRAFT, JSON, MAZES, READY


class DoorPlacementTests(SimpleTestCase):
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
        data = {**READY, "doors_enabled": True}
        draft = self.client.post(MAZES, {**data, "status": "DRAFT"}, content_type=JSON).json()
        self.assertEqual(len(draft["doors"]), 1)
        url = f"{MAZES}{draft['id']}/"
        ready = self.client.put(url, {**data, "revision": 1}, content_type=JSON).json()
        self.assertEqual(ready["doors"], draft["doors"])
        copy = self.client.post(url + "copy/", {"revision": 2}, content_type=JSON).json()
        self.assertEqual(self.client.get(f"{MAZES}{copy['id']}/").json()["doors"], draft["doors"])
        disabled = self.client.put(url, {**READY, "revision": 2, "doors_enabled": False}, content_type=JSON)
        self.assertEqual(disabled.json()["doors"], [])

    def test_draft_can_be_incomplete_but_cannot_publish_key_beyond_finish(self):
        data = {**DRAFT, "doors_enabled": True, "walls": [2, 0, 0, 0, 0, 0],
                "objects": [{"type": "START", "index": 0}, {"type": "FINISH", "index": 1}]}
        self.assertEqual(self.client.post(MAZES, data, content_type=JSON).status_code, 201)
        rejected = self.client.post(MAZES, {**data, "status": "READY"}, content_type=JSON)
        self.assertEqual(rejected.status_code, 400)
        self.assertIn("doors_enabled", rejected.json())
        self.assertEqual(self.client.post(MAZES, {**READY, "doors": []}, content_type=JSON).status_code, 400)
        self.assertEqual(self.client.post(MAZES, {**READY, "doors_enabled": "1"}, content_type=JSON).status_code, 400)
