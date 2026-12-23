from django.test import TestCase

from .test_squads import TeamSetup


class DoorPlayTests(TeamSetup, TestCase):
    def setUp(self):
        super().setUp()
        maze = self.game.maze
        maze.walls = [0] * 6
        maze.placements = maze.placements[:2]
        maze.doors_enabled = True
        maze.doors = [{"a": 0, "b": 3, "key": 1, "symbol": "SUN"}]
        maze.save()

    def test_locked_both_ways_no_step_leak_and_personal_reusable_keys(self):
        before = self.state(0)
        self.assertEqual(before["locks"], {
            "doors": [{"direction": "UP", "symbol": "SUN", "locked": True}], "keys": [], "found": None,
        })
        self.assertNotIn("UP", before["directions"])
        self.move(0, status=409)
        self.assertEqual(self.state(0)["steps"], before["steps"])
        self.assertEqual(self.state(0)["revision"], before["revision"])
        found = self.move(0, "RIGHT")
        self.assertEqual(found["locks"], {"keys": ["SUN"], "found": "SUN", "doors": []})
        self.assertIn("UP", self.move(0, "LEFT")["directions"])
        self.assertEqual(self.move(0)["locks"]["doors"], [{"direction": "DOWN", "symbol": "SUN", "locked": False}])
        self.assertEqual(self.move(0, "DOWN")["position"], 0)
        self.assertEqual(self.state(1)["locks"]["keys"], [])
        self.move(1, status=409)

    def test_members_keep_access_after_using_a_teammates_key(self):
        self.move(1, "RIGHT")
        self.move(1, "LEFT")
        self.together()
        self.assertIn("UP", self.state(0)["directions"])
        self.move(0)
        self.call(1, "CONFIRM")
        self.assertEqual(self.state(0)["locks"]["keys"], ["SUN"])
        self.call(0, "LEAVE")
        self.assertEqual(self.move(0, "DOWN")["position"], 0)

    def test_squad_cannot_cross_without_any_key(self):
        self.together()
        self.move(0, status=409)
        self.assertIsNone(self.state(0)["squad"]["proposal"])
        self.assertEqual(self.state(1)["position"], 0)
