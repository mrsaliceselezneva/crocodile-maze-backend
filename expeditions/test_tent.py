from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase

from catalog.models import MonsterTemplate
from inventory.models import InventoryItem
from inventory.starter import POTION, TENT
from inventory.trade import TENT_ID
from users.testing import bearer_client

from .models import Progress, StudentStats, StudyGroup
from .patrol import location
from .test_game import assign, camp_answer, move, path, start
from .test_patrol import board, instance
from .test_shop import buy, customer, market


class TentTests(TestCase):
    def setUp(self):
        self.group = StudyGroup.objects.create(name="Север")
        self.player = customer("alice", self.group)
        self.alice = bearer_client(self.player)
        self.other = customer("bob", self.group)
        self.bob = bearer_client(self.other)
        self.now = self.enterContext(patch(
            "expeditions.game.current_time", return_value=datetime(2027, 1, 19, 19, 59, 59, tzinfo=UTC),
        ))

    def pitch(self, game, revision, item):
        return camp_answer(self.alice, game, revision, "PITCH", item_id=item)

    def test_purchase_shelter_and_rest_survive_reloads_and_blocked_move(self):
        game = market(self.group)
        shop = move(self.alice, game).json()["shop"]
        tent = shop["buy"][-1]
        self.assertEqual((tent["id"], tent["category"], tent["size"], tent["price"], tent["remaining"]),
                         (TENT_ID, "TENT", "LARGE", 10, 1))
        state = buy(self.alice, game, TENT_ID, offer_index=tent["offer_index"]).json()
        self.assertEqual(state["hero"]["coins"], 30)
        item = state["hero"]["tent_id"]
        self.assertTrue(InventoryItem.objects.filter(pk=item, slot="bag_1").exists())
        self.assertEqual(move(self.bob, game).json()["shop"]["buy"][-1]["remaining"], 0)
        self.assertEqual(buy(self.bob, game, TENT_ID).status_code, 409)
        self.assertEqual(camp_answer(self.bob, game, 1, "PITCH", item_id=item).status_code, 409)
        Progress.objects.filter(student=self.player).update(wounds=3)
        self.assertEqual(self.pitch(game, 2, self.player.inventory.items.get(slot="pocket_1").pk).status_code, 409)
        camp = self.pitch(game, 2, item).json()
        self.assertFalse(InventoryItem.objects.filter(pk=item).exists())
        self.assertEqual((camp["camping"], camp["hero"]["health"], camp["steps"]), (True, 2, 9))
        self.assertEqual(camp["rest_at"], "2027-01-20T00:00:00+04:00")
        self.assertEqual(self.pitch(game, 2, item).status_code, 409)
        self.assertEqual(move(self.alice, game, "LEFT", 3).status_code, 409)
        self.assertTrue(self.alice.get(path(game)).json()["camping"])
        self.now.return_value += timedelta(seconds=1)
        with patch("expeditions.stats.timezone.now", return_value=self.now.return_value):
            from .stats import stats_state
            self.assertEqual(stats_state(self.player.pk, game.pk)["health"], 5)
        after = self.alice.get(path(game)).json()
        self.assertTrue(after["camping"])
        self.assertIsNone(after["rest_at"])
        self.assertEqual(after["hero"]["health"], 5)
        self.assertEqual(after["shop"]["buy"][-1]["remaining"], 1)
        moved = move(self.alice, game, "RIGHT", 3).json()
        self.assertEqual((moved["camping"], moved["hero"]["health"], moved["steps"]), (False, 5, 8))
        self.assertEqual(Progress.objects.get(student=self.player).wounds, 0)
        self.assertEqual(self.pitch(game, 4, item).status_code, 409)

    def test_leaving_before_midnight_gives_no_healing(self):
        game = market(self.group)
        start(self.alice, game)
        Progress.objects.filter(student=self.player).update(wounds=2)
        tent = InventoryItem.objects.create(inventory=self.player.inventory, slot="bag_2", snapshot=TENT)
        self.assertTrue(self.pitch(game, 0, tent.pk).json()["camping"])
        self.assertFalse(move(self.alice, game, "UP", 1).json()["camping"])
        self.now.return_value += timedelta(days=2)
        self.assertEqual(self.alice.get(path(game)).json()["hero"]["health"], 3)

    def test_purchase_and_pitch_tent_in_two_bonus_slots(self):
        game = market(self.group)
        shop = move(self.alice, game).json()["shop"]
        for slot in ("bag_1", "bag_2", "bag_3"):
            self.player.inventory.items.create(slot=slot, snapshot=POTION)
        StudentStats.objects.create(student=self.player, strength=20)
        bought = buy(self.alice, game, TENT_ID, offer_index=shop["buy"][-1]["offer_index"]).json()
        tent_id = bought["hero"]["tent_id"]
        self.assertEqual(self.player.inventory.items.get(pk=tent_id).slot, "bag_4")
        self.assertTrue(self.pitch(game, bought["revision"], tent_id).json()["camping"])

    def test_patrol_can_pass_through_tent_and_fight_a_visible_student(self):
        monster = MonsterTemplate.objects.create(name="Сова", intelligence="SMART", health=9, radius=4, coins=1)
        monster.attacks.create(effect="DAMAGE", value=1, speed=1)
        game = assign(self.group, board(4, [instance(2, monster)]))
        Progress.objects.create(student=self.player, assignment=game, position=1, moves=1, visited=[0, 1])
        tent = InventoryItem.objects.create(inventory=self.player.inventory, slot="bag_1", snapshot=TENT)
        self.assertTrue(self.pitch(game, 1, tent.pk).json()["camping"])
        # Кратчайший путь от 2 к 5 идёт через 1 или 6. Закрываем путь через 6.
        maze = game.maze
        maze.walls[2] = 2
        maze.save(update_fields=["walls"])
        other = Progress.objects.create(student=self.other, assignment=game, position=4, visited=[0, 4])
        move(self.bob, game, "RIGHT", 0)
        game.refresh_from_db()
        self.assertEqual(location(game, 2), 1)
        covered = self.alice.get(path(game)).json()
        self.assertTrue(covered["camping"])
        self.assertIsNone(covered["battle"])
        self.assertIsNone(covered["encounter"])
        self.assertTrue(covered["directions"])
        other.refresh_from_db()
        self.assertEqual(other.position, 5)
        battle = move(self.bob, game, "DOWN", 1).json()
        self.assertIsNotNone(battle["battle"])
        self.assertIsNone(self.alice.get(path(game)).json()["battle"])
        second = InventoryItem.objects.create(inventory=other.student.inventory, slot="bag_1", snapshot=TENT)
        self.assertEqual(camp_answer(self.bob, game, 2, "PITCH", item_id=second.pk).status_code, 409)
        self.assertTrue(InventoryItem.objects.filter(pk=second.pk).exists())
