from datetime import datetime, timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from catalog.starter_catalog import ITEMS
from inventory.models import InventoryItem
from inventory.services import get_items
from maze.routes import first_step

from .game_rules import midnight
from .models import Progress, StepBalance, StudentStats
from .test_game import path
from .test_squads import TeamSetup


class GuidanceTests(TeamSetup, TestCase):
    def setUp(self):
        super().setUp()
        maze = self.game.maze
        # Единственный путь к клетке 5 ведёт через дверь. За ключом нужно зайти в тупик.
        maze.walls = [0, 3, 2, 0, 0, 0]
        maze.placements = maze.placements[:2]
        maze.doors_enabled = True
        maze.doors = [{"a": 0, "b": 3, "key": 1, "symbol": "SUN"}]
        maze.save()
        self.stats = StudentStats.objects.create(student=self.players[0], max_mana=12)
        self.weapon = get_items(self.ids[0])[0]
        self.spell = InventoryItem.objects.create(
            inventory_id=self.ids[0], slot="spell_1",
            snapshot={**ITEMS["guidance"], "id": None, "illustration": None},
        )
        self.clock = self.enterContext(patch("expeditions.game.current_time"))
        self.clock.return_value = midnight(timezone.now(), 1) - timedelta(minutes=20)

    def cast(self, status=200, item=None, actor=0, revision=None):
        response = self.clients[actor].post(path(self.game) + "action/", {
            "action": "GUIDANCE", "item_id": self.spell.pk if item is None else item,
            "revision": self.state(actor)["revision"] if revision is None else revision,
        }, content_type="application/json")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def test_real_hour_survives_midnight_reconnect_and_repeated_requests(self):
        before = self.state(0)
        self.assertNotIn("guidance", before)
        lit = self.cast()
        self.assertEqual(lit["steps"], before["steps"])
        self.assertEqual(lit["hero"]["mana"], 7)
        hint = lit["guidance"]
        self.assertEqual(set(hint), {"direction", "until", "server_time"})
        until = self.clock.return_value + timedelta(hours=1)
        self.assertEqual(datetime.fromisoformat(hint["until"]), until)
        self.assertEqual(datetime.fromisoformat(hint["server_time"]), self.clock.return_value)
        self.cast(409, revision=before["revision"])
        self.clock.return_value = until - timedelta(milliseconds=1)
        self.cast(409)
        self.assertEqual(self.state(0)["guidance"]["until"], hint["until"])
        self.clock.return_value = until
        self.assertNotIn("guidance", self.state(0))
        self.assertEqual(self.cast()["hero"]["mana"], 2)
        self.clock.return_value += timedelta(hours=1)
        self.cast(409)
        self.assertNotIn("guidance", self.state(0))

    def test_only_the_next_step_with_key_detour_turn_and_finish(self):
        self.assertEqual(self.cast()["guidance"]["direction"], "RIGHT")
        self.assertEqual(self.move(0, "RIGHT")["guidance"]["direction"], "LEFT")
        self.assertEqual(self.move(0, "LEFT")["guidance"]["direction"], "UP")
        self.assertEqual(self.move(0)["guidance"]["direction"], "RIGHT")
        self.assertEqual(self.move(0, "RIGHT")["guidance"]["direction"], "RIGHT")
        self.assertNotIn("guidance", self.move(0, "RIGHT"))

    def test_uses_team_keys_but_hint_is_personal(self):
        self.move(1, "RIGHT")
        self.move(1, "LEFT")
        self.together()
        self.assertEqual(self.cast()["guidance"]["direction"], "UP")
        self.assertNotIn("guidance", self.state(1))
        self.call(1, "LEAVE")
        self.assertEqual(self.state(0)["guidance"]["direction"], "RIGHT")

    def test_invalid_casts_do_not_spend_mana(self):
        self.cast(409, item=self.weapon.pk)
        self.cast(409, actor=1)
        StepBalance.objects.filter(student_id=self.ids[0]).update(steps=0)
        self.cast(409)
        StepBalance.objects.filter(student_id=self.ids[0]).update(steps=1)
        self.game.maze.walls = [3] * 6
        self.game.maze.save()
        self.cast(409)
        player = Progress.objects.get(student_id=self.ids[0])
        self.assertEqual(player.mana_spent, 0)
        self.assertIsNone(player.guidance_until)

    def test_open_detour_is_shorter_than_collecting_a_distant_key(self):
        self.assertEqual(first_step(3, bytes(6), 0, 3, ((0, 3, 2, False),)), 1)
        self.assertEqual(first_step(3, bytes(6), 0, 3, ((0, 3, 2, True),)), 3)
