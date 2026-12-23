from datetime import datetime
from unittest.mock import patch

from django.test import TestCase

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from core.management_api import StateConflict
from inventory.models import BAG, InventoryItem, PendingLoot
from inventory.services import get_items
from inventory.starter import POTION, item
from users.testing import bearer_client

from .models import AutomaticGrant, CodeforcesSync, MonsterExperience, Progress, StepBalance, StudentStats, StudyGroup
from .patrol import advance, location
from .test_action_integrity import act
from .test_game import assign, move, path, student
from .test_patrol import board, instance


class BossTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = StudyGroup.objects.create(name="Лес")
        cls.player = student("forest", cls.group, steps=8)
        cls.prize = ItemTemplate.objects.create(
            name="Кираса", category="ARMOR", armor_part="BODY", size="LARGE", defense=3,
            is_equippable=True, equipment_slot="body",
        )
        cls.boss = MonsterTemplate.objects.create(
            name="Страж", intelligence="BOSS", intellect=100, radius=2,
            health=8, coins=19, points=7, drop_item=cls.prize,
        )
        cls.boss.attacks.create(effect="FIRE", speed=1, value=1)
        cls.game = assign(cls.group, board(4, [instance(1, cls.boss)]))

    def setUp(self):
        self.client = bearer_client(self.player)
        self.enterContext(patch("expeditions.dice.randint", return_value=15))
        self.bow = get_items(self.player.pk)[0].pk

    def enter(self):
        reply = move(self.client, self.game, "RIGHT")
        self.assertEqual(reply.status_code, 200, reply.content)
        return reply.json()

    def hit(self, revision=1):
        return act(self.client, self.game, action="ATTACK", item_id=self.bow, revision=revision)

    def test_boss_spends_four_quick_actions_and_learns_between_fights(self):
        first = self.enter()
        self.assertEqual(first["battle"]["remaining"], 2)
        self.assertFalse(first["battle"]["learned"])
        state = self.hit().json()
        self.assertEqual([roll["side"] for roll in state["rolls"]], ["HERO"] + ["MONSTER"] * 4)
        self.assertEqual([roll["bonus"] for roll in state["rolls"][1:]], [100] * 4)
        self.assertEqual((state["hero"]["health"], state["battle"]["remaining"]), (1, 2))
        self.assertTrue(state["battle"]["learned"])
        self.assertTrue(MonsterExperience.objects.get(student=self.player, monster=self.boss).scores)
        # При одном оставшемся HP после смертельного удара ход босса завершается сразу.
        dead = self.hit(2).json()
        self.assertEqual((dead["event"], len(dead["rolls"])), ("DEATH", 2))
        self.assertFalse(MonsterReward.objects.exists())
        self.assertFalse(StudentStats.objects.exists())
        self.assertEqual(act(self.client, self.game, action="RESPAWN", revision=3).status_code, 200)
        with patch("expeditions.game.current_time", return_value=datetime.fromisoformat(dead["movement_locked_until"])):
            retry = move(self.client, self.game, "RIGHT", 4).json()
        self.assertTrue(retry["battle"]["learned"])
        self.assertEqual(retry["battle"]["health"], self.boss.health)

    def test_two_full_actions_and_no_extra_turn_after_reloading(self):
        self.boss.attacks.update(speed=2)
        self.enter()
        state = self.hit().json()
        self.assertEqual([roll["side"] for roll in state["rolls"]], ["HERO", "MONSTER", "MONSTER"])
        self.assertEqual((state["hero"]["health"], state["battle"]["round"]), (3, 2))
        self.assertEqual(self.client.get(path(self.game)).json(), {**state, "event": None, "rolls": []})

    def test_patrol_can_pass_an_adjacent_student_instead_of_chasing(self):
        maze = board(4, [instance(2, self.boss)])
        game = assign(self.group, maze)
        run = Progress(assignment=game, student=self.player, position=1)
        with patch("expeditions.patrol.choice", return_value=3) as choice:
            self.assertFalse(advance(maze, run))
            choice.assert_called_once()
            self.assertIn(1, choice.call_args.args[0])
        self.assertEqual(location(game, 2), 3)
        self.boss.intelligence = "SMART"
        self.boss.drop_item = None
        self.boss.points = 0
        self.boss.save()
        game.patrols = {}
        self.assertTrue(advance(maze, run))
        self.assertEqual(location(game, 2), 1)

    def test_guaranteed_drop_coins_and_points_preserve_earlier_codeforces_balance_without_extra_steps(self):
        CodeforcesSync.objects.create(student=self.player, handle=self.player.username, bonus={"points": 79})
        MonsterTemplate.objects.update(health=1)
        arrival = self.enter()
        enemy = arrival["encounter"]
        self.assertEqual((enemy["kind"], enemy["intelligence"], enemy["points"]), ("MONSTER", "BOSS", 7))
        self.assertEqual((enemy["drop_item_name"], enemy["drop_chance"], enemy["drop_item_available"]), ("Кираса", 100, True))
        self.assertNotIn("drop_item_id", enemy)
        with patch("catalog.rewards.randbelow") as roll:
            result = self.hit().json()
            self.assertEqual(self.hit().status_code, 409)
            roll.assert_not_called()
        self.assertEqual((result["event"], result["hero"]["coins"], result["steps"]), ("VICTORY", 19, 7))
        self.assertIn("Получено 19 мон. Баллы развития +7.", result["log"][-1])
        self.assertEqual(StepBalance.objects.get(student=self.player).steps, 7)
        self.assertEqual(MonsterReward.objects.get(player=self.player).points, 7)
        history = AutomaticGrant.objects.filter(student=self.player, source="VICTORY", group=self.group)
        self.assertCountEqual(history.values_list("resource", "amount"), [("POINTS", 7), ("COINS", 19)])
        self.assertIn(self.boss.name, history.get(resource="POINTS").detail)
        stats = StudentStats.objects.get(student=self.player)
        self.assertEqual((stats.points, stats.revision), (14, 1))
        self.assertEqual(CodeforcesSync.objects.get(student=self.player).bonus, {"points": 79})
        self.assertEqual(InventoryItem.objects.get(slot="bag_1").snapshot["id"], self.prize.pk)
        self.game.refresh_from_db()
        self.assertEqual((self.game.slain, self.game.looted_mimics), ([1], []))

    def test_full_bag_preserves_drop_and_credits_points_once_before_the_choice(self):
        MonsterTemplate.objects.update(health=1)
        StudentStats.objects.create(student=self.player, points=2, revision=5)
        packed = [self.player.inventory.items.create(slot=slot, snapshot=POTION) for slot in BAG]
        jacket = item("armor", "Куртка", "", "ARMOR", "FULL", defense=1)
        self.player.inventory.items.create(slot="armor_1", snapshot={**jacket, "armor_part": "BODY"})
        self.enter()
        state = self.hit().json()
        loot = state["hero"]["loot"]
        self.assertEqual((loot["name"], loot["category"], loot["price"]), (self.prize.name, "ARMOR", 0))
        self.assertEqual(self.client.get(path(self.game)).json()["hero"]["loot"], loot)
        self.assertEqual(state["log"][-1], "Получено 19 мон. Баллы развития +7.")
        self.assertEqual(StudentStats.objects.get().points, 9)
        take = {"action": "TAKE", "item_id": loot["id"], "revision": 2, "discard_ids": [p.pk for p in packed[:2]]}
        result = act(self.client, self.game, **take)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["log"], [*state["log"], "Получено «Кираса»."])
        self.assertEqual(act(self.client, self.game, **take).status_code, 409)
        self.assertFalse(PendingLoot.objects.exists())
        self.assertEqual(InventoryItem.objects.get(slot="bag_1").snapshot["name"], self.prize.name)
        stats = StudentStats.objects.get()
        self.assertEqual((stats.points, stats.revision), (9, 6))
        self.player.inventory.refresh_from_db()
        self.assertEqual(self.player.inventory.coins, 19)

    def test_full_bag_still_allows_equip_when_armor_slots_are_empty(self):
        MonsterTemplate.objects.update(health=1)
        for slot in BAG:
            self.player.inventory.items.create(slot=slot, snapshot=POTION)
        self.enter()
        state = self.hit().json()
        self.assertIsNone(state["hero"]["loot"])
        self.assertEqual(InventoryItem.objects.get(slot="armor_1").snapshot["id"], self.prize.pk)
        self.assertEqual(state["hero"]["defense"], 3)

    def test_other_reward_categories_with_no_free_slot_and_declined_item(self):
        for category, fields in (
            ("WEAPON", {"damage": 1, "equipment_slot": "hands", "is_equippable": True}),
            ("SHIELD", {"defense": 1, "equipment_slot": "hands", "is_equippable": True}),
            ("CONSUMABLE", {"is_usable": True}),
        ):
            with self.subTest(category=category):
                prize = ItemTemplate.objects.create(name=category, category=category, **fields)
                MonsterTemplate.objects.update(health=1, drop_item=prize)
                group = StudyGroup.objects.create(name=f"Группа {category}")
                game = assign(group, self.game.maze)
                player = student(f"player{category}", group, steps=3)
                client = bearer_client(player)
                bow = get_items(player.pk)[0]
                for slot in BAG:
                    player.inventory.items.create(slot=slot, snapshot=POTION)
                move(client, game, "RIGHT")
                state = act(client, game, action="ATTACK", revision=1, item_id=bow.pk).json()
                loot = state["hero"]["loot"]
                self.assertEqual(loot["category"], category)
                self.assertEqual(loot["name"], prize.name)
                self.assertEqual(state["log"][-1], "Получено 19 мон. Баллы развития +7.")
                left = act(client, game, action="LEAVE", revision=2, item_id=loot["id"]).json()
                self.assertEqual(left["log"], [*state["log"], f"Предмет «{prize.name}» оставлен в лабиринте."])
                self.assertEqual(left["hero"]["coins"], 19)
                self.assertEqual(StudentStats.objects.get(student=player).points, 7)
                self.assertFalse(player.inventory.pending.exists())

    def test_failed_inventory_transfer_rolls_back_points_and_allows_retry(self):
        MonsterTemplate.objects.update(health=1)
        self.enter()
        with patch("expeditions.combat.receive_reward", side_effect=StateConflict("Ошибка инвентаря.")):
            self.assertEqual(self.hit().status_code, 409)
        self.assertFalse(StudentStats.objects.exists())
        self.assertFalse(MonsterReward.objects.exists())
        self.assertEqual(Progress.objects.get().revision, 1)
        self.assertEqual(self.hit().json()["event"], "VICTORY")
        self.assertEqual(StudentStats.objects.get().points, 7)
