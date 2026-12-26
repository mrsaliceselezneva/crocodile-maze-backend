from datetime import timedelta
from importlib import import_module
from unittest.mock import patch

from django.apps import apps
from django.db import connection
from django.test import TestCase
from django.utils import timezone

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from inventory.models import BAG, Inventory, InventoryItem, PendingLoot
from inventory.starter import POTION

from .game_rules import midnight
from .models import AutomaticGrant, Progress, StudentStats
from .test_action_integrity import act
from .test_squads import TeamSetup


class SafeChestTests(TeamSetup, TestCase):
    def setUp(self):
        super().setUp()
        self.weapon = ItemTemplate.objects.create(
            name="Посох", category="WEAPON", size="LARGE", damage=4,
            is_equippable=True, equipment_slot="hands",
        )
        mimic = MonsterTemplate.objects.create(name="Сундук", kind="MIMIC", health=1, drop_item=self.weapon, coins=7)
        maze = self.game.maze
        maze.placements = maze.placements[:2] + [{"index": 3, "type": "CHEST", "monster_id": mimic.pk}]
        maze.save(update_fields=["placements"])
        self.clock = self.enterContext(patch("expeditions.game.current_time", return_value=timezone.now()))
        self.roll = self.enterContext(patch("expeditions.chests.randbelow", return_value=0))
        self.prizes = InventoryItem.objects.filter(snapshot__id=self.weapon.pk)

    def action(self, i, name, *, status=200, revision=None, **data):
        if revision is None:
            revision = self.state(i)["revision"]
        response = act(self.clients[i], self.game, action=name, revision=revision, **data)
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def assert_peaceful(self, run):
        self.assertIsNone(run["encounter"])
        self.assertIsNone(run["battle"])
        self.assertFalse(run["can_open"])
        self.assertIn("без боя", " ".join(run["log"]).lower())

    def assert_only_item(self):
        self.assertFalse(MonsterReward.objects.exists())
        self.assertFalse(Inventory.objects.filter(coins__gt=0).exists())
        self.assertFalse(StudentStats.objects.filter(points__gt=0).exists())
        self.assertFalse(AutomaticGrant.objects.filter(resource__in=["COINS", "POINTS"]).exists())
        self.game.refresh_from_db()
        self.assertEqual((self.game.slain, self.game.looted_mimics), ([3], [3]))

    def test_solo_grants_one_weapon_and_closes_chest_for_everyone(self):
        before = self.move(0)
        self.move(1)
        self.assertTrue(self.state(0)["can_open"])
        self.roll.assert_not_called()
        opened = self.action(0, "OPEN")
        self.assertEqual((opened["event"], opened["steps"]), ("OPEN", before["steps"]))
        self.assert_peaceful(opened)
        self.assertIsNone(opened["hero"]["loot"])
        self.assertEqual(self.prizes.get().inventory_id, self.ids[0])
        self.action(0, "OPEN", revision=before["revision"], status=409)
        self.action(0, "OPEN", status=409)
        self.assertFalse(self.state(1)["can_open"])
        self.action(1, "OPEN", status=409)
        self.roll.assert_called_once_with(10_000)
        self.assertEqual(self.prizes.count(), 1)
        self.assert_only_item()

    def test_skeleton_pays_only_for_a_real_encounter(self):
        before = self.move(0)
        Progress.objects.filter(student_id=self.ids[0]).update(
            companion="SKELETON", companion_day=midnight(self.clock.return_value).date(),
        )
        opened = self.action(0, "OPEN")
        self.assert_peaceful(opened)
        self.assertEqual(opened["hero"]["health"], before["hero"]["health"])
        self.clock.return_value += timedelta(days=1)
        self.move(1)
        Progress.objects.filter(student_id=self.ids[1]).update(
            companion="SKELETON", companion_day=midnight(self.clock.return_value).date(),
        )
        health = self.state(1)["hero"]["health"]
        attack = self.action(1, "OPEN")
        self.assertEqual((attack["encounter"]["kind"], attack["hero"]["health"]), ("MIMIC", health - 1))

    @patch("expeditions.companion_combat.randrange", return_value=0)
    @patch("expeditions.dice.randint", return_value=15)
    def test_banshee_escape_does_not_turn_revealed_mimic_back_into_a_chest(self, die, chance):
        self.roll.return_value = 9999
        MonsterTemplate.objects.get(kind="MIMIC").attacks.create(effect="DAMAGE", value=10, speed=2)
        self.move(0)
        Progress.objects.filter(student_id=self.ids[0]).update(companion="BANSHEE")
        opened = self.action(0, "OPEN")
        self.assertEqual(opened["hero"]["health"], 4)
        escaped = self.action(0, "END_TURN")
        self.assertEqual((escaped["event"], escaped["position"], escaped["hero"]["health"]), ("FLEE", 0, 1))
        self.assertFalse(self.prizes.exists())
        self.move(0)
        self.assertEqual(self.action(0, "OPEN")["encounter"]["kind"], "MIMIC")
        self.roll.assert_called_once_with(10_000)
        chance.assert_called_once_with(100)

    def test_upgrade_preserves_mimic_in_an_existing_battle(self):
        self.roll.return_value = 9999
        self.move(0)
        self.action(0, "OPEN")
        # В старой версии сохранялся только бой, без списка раскрытых мимиков.
        self.game.revealed_mimics = []
        self.game.save(update_fields=["revealed_mimics"])
        upgrade = import_module("expeditions.migrations.0033_revealed_mimics")
        upgrade.remember_open_battles(apps, connection.schema_editor())
        self.game.refresh_from_db()
        self.assertEqual(self.game.revealed_mimics, [3])
        self.assertEqual(self.state(0)["encounter"]["kind"], "MIMIC")

    def test_cannot_roll_without_a_weapon(self):
        self.move(0)
        InventoryItem.objects.filter(inventory_id=self.ids[0], snapshot__category="WEAPON").delete()
        self.action(0, "OPEN", status=409)
        self.roll.assert_not_called()
        self.assertTrue(self.state(0)["can_open"])

    def test_squad_rolls_only_after_confirmation_and_gives_one_copy(self):
        self.together()
        self.move(0)
        self.call(1, "CONFIRM")
        proposal = self.action(1, "OPEN")
        self.assertEqual(proposal["squad"]["proposal"]["direction"], "OPEN")
        self.assertFalse(self.prizes.exists())
        self.roll.assert_not_called()
        before = [self.state(i) for i in (0, 1)]
        opened = self.call(0, "CONFIRM")
        self.assertEqual(opened["event"], "OPEN")
        for i in (0, 1):
            run = self.state(i)
            self.assert_peaceful(run)
            self.assertIsNone(run["squad"]["proposal"])
            self.assertEqual(run["steps"], before[i]["steps"])
            self.assertEqual(run["revision"], before[i]["revision"] + 1)
        self.call(0, "CONFIRM", status=409)
        self.action(1, "OPEN", status=409)
        self.roll.assert_called_once_with(10_000)
        self.assertIn(self.prizes.get().inventory_id, self.ids[:2])
        self.assert_only_item()

    def test_leader_opens_for_team_and_only_recipient_can_decline_full_bag_loot(self):
        self.together()
        self.call(0, "ELECT", 0)
        self.call(1, "ELECT", 0)
        before = self.move(0)
        for index in (0, 1):
            for slot in BAG:
                InventoryItem.objects.create(inventory_id=self.ids[index], slot=slot, snapshot=POTION)
        self.action(1, "OPEN")
        self.roll.assert_not_called()
        opened = self.action(0, "OPEN")
        self.assertEqual((opened["event"], opened["steps"]), ("OPEN", before["steps"]))
        self.assert_peaceful(opened)
        self.roll.assert_called_once_with(10_000)
        pending = PendingLoot.objects.get()
        self.assertIn(pending.inventory_id, self.ids[:2])
        owner = self.ids.index(pending.inventory_id)
        self.assertIsNone(self.state(1 - owner)["hero"]["loot"])
        self.assertEqual(self.state(owner)["hero"]["loot"]["name"], self.weapon.name)
        self.action(1 - owner, "LEAVE", item_id=pending.pk, status=409)
        self.action(owner, "LEAVE", item_id=pending.pk)
        self.assertFalse(PendingLoot.objects.exists())
        self.assertFalse(self.prizes.exists())
        self.assert_only_item()

        self.clock.return_value += timedelta(days=1)
        self.assertTrue(self.move(2)["can_open"])
        again = self.action(2, "OPEN")
        self.assertEqual((again["encounter"]["kind"], again["encounter"]["drop_chance"]), ("MIMIC", 0))
        self.roll.assert_called_once_with(10_000)

    def test_escape_and_other_player_keep_a_mimic_until_its_next_spawn(self):
        self.roll.return_value = 9999
        self.move(0)
        self.move(1)
        self.assertEqual(self.action(0, "OPEN")["encounter"]["kind"], "MIMIC")
        self.action(0, "OPEN", status=409)
        self.action(1, "OPEN", status=409)
        self.roll.return_value = 0
        with patch("expeditions.combat.randrange", return_value=0):
            escaped = self.action(0, "FLEE")
        self.assertEqual((escaped["position"], escaped["battle"]), (0, None))
        again = self.action(1, "OPEN")
        self.assertEqual(again["encounter"]["kind"], "MIMIC")
        self.roll.assert_called_once_with(10_000)
        with patch("expeditions.dice.randint", return_value=15), patch("catalog.rewards.randbelow", return_value=99):
            victory = self.action(1, "ATTACK", item_id=again["hero"]["weapons"][0]["id"])
        self.assertEqual(victory["event"], "VICTORY")
        self.assertFalse(self.prizes.exists())
        self.clock.return_value += timedelta(days=1)
        self.move(0)
        self.assert_peaceful(self.action(0, "OPEN"))
        self.assertEqual(self.roll.call_count, 2)
        self.assertEqual(self.prizes.get().inventory_id, self.ids[0])

    def test_unavailable_weapon_always_means_combat_without_a_roll(self):
        self.weapon.is_active = False
        self.weapon.save(update_fields=["is_active"])
        self.move(0)
        opened = self.action(0, "OPEN")
        self.assertEqual((opened["encounter"]["kind"], opened["encounter"]["drop_chance"]), ("MIMIC", 0))
        self.assertIsNotNone(opened["battle"])
        self.roll.assert_not_called()
