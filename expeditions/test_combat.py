from datetime import UTC, datetime, timedelta
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from inventory.models import InventoryItem
from inventory.services import get_items, move_item
from inventory.starter import LARGE_POTION, POTION, item
from users.testing import bearer_client

from .models import Membership, Progress, StepBalance, StudentStats, StudyGroup
from .test_game import assign, camp_answer, move, path, start, student


class CombatTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = StudyGroup.objects.create(name="Лес")
        cls.game = assign(cls.group)
        cls.student = student("forest", cls.group, steps=20)
        cls.other = student("river", cls.group, steps=20)
        cls.enemy = MonsterTemplate.objects.create(name="Волк", health=5, coins=6, intelligence="STATIC")
        cls.enemy.attacks.create(effect="DAMAGE", value=3, speed=2)
        cls.prize = ItemTemplate.objects.create(
            name="Клинок", category="WEAPON", damage=1, is_equippable=True, equipment_slot="hands",
        )
        cls.mimic = MonsterTemplate.objects.create(
            name="Сундук", kind="MIMIC", health=1, drop_item=cls.prize, coins=3
        )
        maze = cls.game.maze
        maze.placements = maze.placements[:2] + [
            {"index": 3, "type": "CAMP"}, {"index": 4, "type": "MONSTER", "monster_id": cls.enemy.pk},
            {"index": 1, "type": "CHEST", "monster_id": cls.mimic.pk},
            {"index": 2, "type": "MERCHANT"},
        ]
        maze.save(update_fields=["placements"])

    def setUp(self):
        # Для прежних сценариев раундов и наград фиксируем обычное попадание.
        self.d20 = self.enterContext(patch("expeditions.dice.randint", return_value=15))
        self.client = bearer_client(self.student)
        self.url = path(self.game)
        self.revision = 0
        self.bow = get_items(self.student.pk)[0].pk

    def go(self, direction):
        response = move(self.client, self.game, direction, self.revision)
        self.assertEqual(response.status_code, 200, response.content)
        self.revision += 1
        self.assertEqual(response.json()["revision"], self.revision)
        return response.json()

    def act(self, action="ATTACK", item=None, status=200, **extra):
        if item is None and action == "ATTACK":
            item = self.bow
        data = {"action": action, "revision": self.revision, **extra}
        if item is not None:
            data["item_id"] = item
        response = self.client.post(self.url + "action/", data, content_type="application/json")
        self.assertEqual(response.status_code, status, response.content)
        if status == 200:
            self.revision += 1
            self.assertEqual(response.json()["revision"], self.revision)
        return response.json()

    def fight(self):
        if self.go("UP")["camp_pending"]:
            self.act("SAVE_CAMP")
        return self.go("RIGHT")

    def test_natural_faces_override_bonuses_and_target_and_cannot_replay(self):
        StudentStats.objects.create(student=self.student, max_health=11)
        self.enemy.defense = 99
        self.enemy.save()
        self.fight()
        self.d20.side_effect = [20, 1, 1, 20]
        first = self.act()
        self.assertEqual((first["battle"]["health"], first["hero"]["health"]), (1, 11))
        self.assertEqual([(r["side"], r["face"], r["damage"]) for r in first["rolls"]],
                         [("HERO", 20, 4), ("MONSTER", 1, 0)])
        self.assertEqual(self.client.get(self.url).json()["rolls"], [])
        self.assertEqual(self.d20.call_count, 2)
        second = self.act()
        self.assertEqual((second["battle"]["health"], second["hero"]["health"]), (1, 5))

    def test_old_wounds_after_armor_change_cannot_kill_on_a_miss(self):
        self.fight()
        Progress.objects.filter(student=self.student).update(wounds=12)
        self.d20.side_effect = [1, 1, 1, 20]
        missed = self.act()
        self.assertEqual((missed["event"], missed["hero"]["health"]), ("ATTACK", 1))
        self.assertEqual(self.act()["event"], "DEATH")

    def test_critical_attack_beats_dodging_and_excess_strength_does_not_change_staff_damage(self):
        StudentStats.objects.create(student=self.student, strength=8, intellect=3, dexterity=4, max_health=23)
        self.enemy.attacks.update(allowed_stats=["intellect", "strength"])
        self.enemy.intellect = 5
        self.enemy.dexterity = 2
        self.enemy.save()
        staff = InventoryItem.objects.get(pk=self.bow)
        staff.snapshot.update(name="Посох", allowed_stats=["intellect"])
        staff.save()
        state = self.fight()
        hero = state["hero"]
        self.assertEqual((hero["health"], hero["max_health"], hero["potions"][0]["value"]), (23, 23, 3))
        self.assertEqual((state["battle"]["dodge_chance"], state["battle"]["flee_chance"]), (70, 45))
        self.assertEqual((hero["weapons"][0]["bonus"], hero["weapons"][0]["value"]), (3, 2))
        self.d20.side_effect = [20, 7, 5]
        self.act("DODGE")
        with patch("expeditions.combat.randrange") as chance:
            crit = self.act("END_TURN")
            chance.assert_not_called()
        self.assertEqual(crit["hero"]["health"], 17)
        self.assertEqual(crit["rolls"][0]["stat"], "intellect")
        tied = self.act()
        self.assertEqual([(r["bonus"], r["target"], r["damage"]) for r in tied["rolls"]],
                         [(3, 10, 1), (5, 10, 1)])

    def test_dagger_chooses_higher_stat_and_half_damage_rounds_down(self):
        StudentStats.objects.create(student=self.student, strength=2, dexterity=4)
        swap = self.fight()["hero"]["swaps"][0]
        self.act("SWAP", swap["item_id"], hand_id=self.bow)
        self.d20.side_effect = [6, 1, 7]
        miss = self.act("ATTACK", swap["item_id"])
        self.assertEqual(miss["rolls"][0]["stat"], "dexterity")
        self.assertEqual(miss["battle"]["health"], 5)
        hit = self.act("ATTACK", swap["item_id"])
        self.assertEqual(hit["battle"]["health"], 4)

    @patch("expeditions.combat.randrange", side_effect=[59, 60])
    def test_dodge_persists_until_first_strike_and_cannot_be_stacked(self, roll):
        for action in ("DODGE", "FLEE"):
            self.act(action, status=409)
        battle = self.fight()["battle"]
        self.assertEqual((battle["dodge_chance"], battle["flee_chance"], battle["dodging"]), (60, 35, False))
        for action in ("DODGE", "FLEE"):
            self.act(action, self.bow, status=400)
            self.act(action, status=400, dodge_chance=100, flee_chance=100)
        ready = self.act("DODGE")
        self.assertEqual((ready["event"], ready["battle"]["remaining"]), ("DODGE", 1))
        self.assertTrue(ready["battle"]["dodging"])
        self.act("DODGE", status=409)
        self.act("FLEE", status=409)
        self.assertEqual(self.client.get(self.url).json(), {**ready, "event": None})
        roll.assert_not_called()
        defended = self.act("END_TURN")
        self.assertEqual(defended["hero"]["health"], 4)
        self.assertEqual((defended["rolls"][0]["reduced"], defended["rolls"][0]["damage"]), (2, 1))
        self.assertFalse(defended["battle"]["dodging"])
        roll.assert_called_once_with(100)
        self.act("DODGE")
        self.assertEqual(self.act("END_TURN")["hero"]["health"], 1)
        self.assertEqual(roll.call_count, 2)

    @patch("expeditions.combat.randrange", side_effect=[59, 60])
    def test_defense_is_one_attempt_per_round_and_blocks_for_the_entire_enemy_turn(self, roll):
        self.enemy.attacks.update(speed=1, value=2)
        self.act("DEFEND", status=409)
        start = self.fight()
        self.assertEqual((start["battle"]["defend_chance"], start["battle"]["defense_bonus"]), (60, 3))
        self.act("DEFEND", self.bow, status=400)
        self.act("DEFEND", status=400, defense_gain=7)
        self.d20.return_value = 11
        defended = self.act("DEFEND")
        self.assertTrue(defended["battle"]["defending"])
        self.assertEqual((defended["defense_result"], defended["hero"]["defense"]), (3, 3))
        self.assertEqual(defended["battle"]["remaining"], 1)
        fresh = self.client.get(self.url).json()
        self.assertNotIn("defense_result", fresh)
        self.assertEqual(fresh["battle"], defended["battle"])
        self.act("DEFEND", status=409)
        self.act("FLEE", status=409)
        end = self.act("END_TURN")
        self.assertEqual([(r["damage"], r["target"]) for r in end["rolls"]], [(1, 13), (1, 13)])
        self.assertFalse(end["battle"]["defending"])
        self.assertEqual((end["battle"]["defense_gain"], end["hero"]["defense"]), (0, 0))
        failed = self.act("DEFEND")
        self.assertEqual((failed["defense_result"], failed["hero"]["defense"]), (0, 0))
        self.assertTrue(failed["battle"]["defending"])
        self.act("DEFEND", status=409)
        self.assertEqual(roll.call_count, 2)

    @patch("expeditions.combat.randrange", return_value=0)
    def test_defense_and_dodge_can_combine_and_report_last_action(self, roll):
        StudentStats.objects.create(student=self.student, strength=10, dexterity=5, intellect=4)
        battle = self.fight()["battle"]
        self.assertEqual((battle["defend_chance"], battle["defense_bonus"]), (89, 5))
        self.assertEqual((battle["dodge_chance"], battle["dodge_reduction"]), (80, 3))
        self.assertEqual(battle["flee_chance"], 50)
        self.act("DODGE")
        end = self.act("DEFEND")
        self.assertEqual((end["defense_result"], end["battle"]["defense_gain"]), (5, 0))
        self.assertEqual((end["rolls"][0]["target"], end["rolls"][0]["reduced"], end["rolls"][0]["damage"]),
                         (15, 3, 0))
        self.assertEqual(end["hero"]["health"], 5)
        self.assertEqual(roll.call_count, 2)

    @patch("expeditions.combat.randrange", return_value=44)
    def test_escape_uses_intellect_against_strength_regardless_of_dexterity(self, roll):
        StudentStats.objects.create(student=self.student, strength=1, dexterity=30, intellect=5)
        self.enemy.strength = 3
        self.enemy.dexterity = 10
        self.enemy.save()
        state = self.fight()["battle"]
        self.assertEqual((state["flee_chance"], state["defend_chance"], state["dodge_chance"]), (45, 50, 95))
        self.assertEqual(self.act("FLEE")["position"], 3)
        roll.assert_called_once_with(100)

    @patch("expeditions.combat.randrange", return_value=62)
    def test_moving_a_bow_to_the_bag_changes_pending_dodge_and_escape(self, roll):
        start = self.fight()
        swap = start["hero"]["swaps"][0]
        self.act("DODGE")
        end = self.act("SWAP", swap["item_id"], hand_id=swap["hand_id"])
        self.assertTrue(end["rolls"][0]["dodged"])
        self.assertEqual((end["battle"]["dodge_chance"], end["battle"]["flee_chance"]), (63, 37))
        self.assertEqual(end["battle"]["defend_chance"], start["battle"]["defend_chance"])

    @patch("expeditions.combat.randrange", return_value=0)
    def test_dagger_attack_leaves_one_action_for_dodge_after_reload(self, roll):
        dagger = InventoryItem.objects.get(inventory_id=self.student.pk, slot="pocket_2")
        move_item(self.student.pk, dagger.pk, "right_hand")
        self.fight()
        hit = self.act("ATTACK", dagger.pk)
        self.assertEqual([r["side"] for r in hit["rolls"]], ["HERO"])
        self.assertEqual((hit["battle"]["round"], hit["battle"]["remaining"]), (1, 1))
        self.assertFalse(hit["battle"]["dodging"])
        self.assertEqual(self.client.get(self.url).json()["battle"], hit["battle"])
        roll.assert_not_called()

        defended = self.act("DODGE")
        self.assertEqual([(r["side"], r["dodged"]) for r in defended["rolls"]], [("MONSTER", True)])
        self.assertEqual(defended["hero"]["health"], hit["hero"]["health"] - 1)
        self.assertEqual(defended["rolls"][0]["reduced"], 2)
        self.assertEqual((defended["battle"]["round"], defended["battle"]["remaining"]), (2, 2))
        roll.assert_called_once_with(100)

    def test_end_turn_skips_both_actions_or_the_one_left_after_a_dagger_hit(self):
        self.enemy.attacks.update(value=1)
        dagger = InventoryItem.objects.get(inventory_id=self.student.pk, slot="pocket_2")
        move_item(self.student.pk, dagger.pk, "right_hand")
        start = self.fight()
        skipped = self.act("END_TURN")
        self.assertEqual((skipped["battle"]["round"], skipped["battle"]["remaining"]), (2, 2))
        self.assertEqual((skipped["battle"]["health"], skipped["hero"]["health"]), (5, 4))

        hit = self.act("ATTACK", dagger.pk)
        self.assertEqual((hit["battle"]["remaining"], hit["hero"]["health"]), (1, 4))
        ended = self.act("END_TURN")
        self.assertEqual((ended["battle"]["round"], ended["battle"]["remaining"]), (3, 2))
        self.assertEqual((ended["battle"]["health"], ended["hero"]["health"]), (4, 3))
        self.assertEqual(ended["steps"], start["steps"])

    @patch("expeditions.combat.randrange", return_value=0)
    def test_second_action_dodge_only_prevents_first_of_two_quick_hits(self, roll):
        self.enemy.attacks.update(speed=1)
        swap = self.fight()["hero"]["swaps"][0]
        self.act("SWAP", swap["item_id"], hand_id=swap["hand_id"])
        state = self.act("DODGE")
        self.assertEqual((state["hero"]["health"], state["battle"]["round"]), (1, 2))
        self.assertEqual([r["damage"] for r in state["rolls"]], [1, 3])
        self.assertFalse(state["battle"]["dodging"])
        roll.assert_called_once_with(100)

    @patch("expeditions.tactics.choose", side_effect=[0, 1, 1, 2, 0])
    @patch("expeditions.combat.randrange", return_value=0)
    def test_dodge_waits_through_healing_but_expires_after_a_harmless_turn(self, roll, choose):
        self.enemy.attacks.update(effect="DEFENSE", speed=1)
        self.enemy.attacks.create(effect="HEAL", speed=1, value=1)
        self.enemy.attacks.create(effect="POISON", speed=1, value=2)
        self.fight()
        self.act("DODGE")
        self.assertFalse(self.act("END_TURN")["battle"]["dodging"])
        roll.assert_not_called()
        self.act("DODGE")
        self.assertEqual(self.act("END_TURN")["hero"]["health"], 5)
        roll.assert_called_once_with(100)

    @patch("expeditions.combat.randrange", return_value=34)
    def test_escape_to_previous_camp_preserves_wounds_and_costs_no_steps(self, roll):
        StepBalance.objects.filter(student=self.student).update(steps=2)
        self.fight()
        before = self.act()
        with patch("expeditions.game.advance") as advance:
            escaped = self.act("FLEE")
            advance.assert_not_called()
        self.assertEqual((escaped["event"], escaped["position"], escaped["facing"]), ("FLEE", 3, "LEFT"))
        self.assertIsNone(escaped["battle"])
        self.assertFalse(escaped["camp_pending"])
        self.assertEqual((escaped["hero"]["health"], escaped["steps"]), (2, 0))
        for field in ("moves", "visited", "checkpoint"):
            self.assertEqual(escaped[field], before[field])
        self.assertEqual(escaped["hero"], {**before["hero"], "swaps": []})
        with patch("expeditions.game.current_time", return_value=datetime.now(UTC) + timedelta(days=1)):
            self.assertEqual(self.client.get(self.url).json()["hero"]["health"], 5)
        self.assertFalse(MonsterReward.objects.exists())
        self.act("FLEE", status=409)
        roll.assert_called_once_with(100)

    @patch("expeditions.combat.randrange", return_value=35)
    def test_failed_escape_gives_monster_both_actions_and_can_be_lethal(self, roll):
        StudentStats.objects.create(student=self.student, max_health=11)
        self.enemy.attacks.update(speed=1)
        self.fight()
        failed = self.act("FLEE")
        self.assertEqual((failed["event"], failed["hero"]["health"], failed["position"]), ("FLEE", 5, 4))
        self.assertEqual((failed["battle"]["round"], failed["battle"]["remaining"]), (2, 2))
        self.assertIn("Не удалось сбежать", failed["log"][0])
        self.act("FLEE", status=409, revision=failed["revision"] - 1)
        end = self.act("FLEE")
        self.assertEqual((end["event"], end["position"], end["steps"]), ("DEATH", 4, 18))
        self.assertIn("Не удалось сбежать", end["log"][0])
        self.assertIn("Поражение", end["log"][-1])
        self.assertEqual(roll.call_count, 2)

    @patch("expeditions.combat.randrange", return_value=0)
    def test_mimic_closes_again_and_only_pays_for_a_victory(self, roll):
        self.enterContext(patch("expeditions.chests.randbelow", return_value=9999))
        maze = self.game.maze
        maze.placements = maze.placements[:2] + [{"index": 3, "type": "CHEST", "monster_id": self.mimic.pk}]
        maze.save(update_fields=["placements"])
        self.assertTrue(self.go("UP")["can_open"])
        self.act("FLEE", status=409)
        self.act("OPEN")
        escaped = self.act("FLEE")
        self.assertEqual((escaped["position"], escaped["hero"]["coins"]), (0, 0))
        self.assertFalse(MonsterReward.objects.exists())
        again = self.go("UP")
        self.assertTrue(again["can_open"])
        self.assertIsNone(again["encounter"])
        self.assertEqual(self.act("OPEN")["battle"]["round"], 1)
        self.assertEqual(self.act()["hero"]["coins"], 3)
        self.assertEqual(MonsterReward.objects.count(), 1)

    @patch("expeditions.combat.randrange", return_value=0)
    def test_escape_skips_a_cell_where_another_member_is_fighting(self, roll):
        maze = self.game.maze
        maze.placements = [obj for obj in maze.placements if obj["type"] != "CAMP"]
        maze.save(update_fields=["placements"])
        self.fight()
        Progress.objects.create(assignment=self.game, student=self.other, position=3, battle={"home": 3})
        escaped = self.act("FLEE")
        self.assertEqual((escaped["position"], escaped["facing"]), (0, "UP"))

    def test_quick_full_and_potions_in_and_out_of_combat(self):
        StudentStats.objects.create(student=self.student, max_health=11)
        state = self.fight()
        self.assertEqual(state["directions"], [])
        bow = next(w["id"] for w in state["hero"]["weapons"] if w["name"] == "Лук")
        self.assertEqual((state["battle"]["round"], state["battle"]["remaining"]), (1, 2))
        [potion] = state["hero"]["potions"]
        self.assertEqual((potion["slot"], potion["speed"]), ("pocket_1", 1))
        p1 = potion["id"]
        self.assertFalse(state["battle"]["monster_first"])
        self.act("USE", p1, 409)
        self.act("ATTACK", p1, 409)
        self.act("ATTACK", 0, 409)
        self.act("SELL", bow, 400)
        self.act("CLAIM", 1, 400)
        state = self.act()
        self.assertEqual(state["facing"], "RIGHT")
        self.assertEqual((state["battle"]["health"], state["hero"]["health"]), (3, 8))
        self.assertEqual((state["battle"]["round"], state["battle"]["remaining"]), (2, 2))
        used = self.act("USE", p1)
        self.assertEqual((used["hero"]["health"], used["battle"]["remaining"]), (10, 1))
        self.assertFalse(InventoryItem.objects.filter(pk=p1).exists())
        self.act("USE", p1, 409)
        self.act("ATTACK", bow, 409)
        self.assertEqual(self.act("END_TURN")["hero"]["health"], 7)
        self.act()
        end = self.act()
        self.assertEqual((end["event"], end["hero"]["coins"], end["steps"]), ("VICTORY", 6, 18))
        p2 = InventoryItem.objects.create(inventory_id=self.student.pk, snapshot=POTION, slot="bag_2")
        used = self.act("USE", p2.pk)
        self.assertEqual((used["hero"]["health"], used["steps"], used["hero"]["potions"]), (6, 18, []))
        self.act("USE", p2.pk, 409)
        camp = self.go("LEFT")
        self.assertEqual((camp["event"], camp["hero"]["health"]), ("CAMP", 6))
        self.act("SKIP_CAMP")
        self.assertEqual(self.go("RIGHT")["cell"], "EMPTY")
        self.act(status=409)
        self.assertEqual(MonsterReward.objects.count(), 1)
        other = bearer_client(self.other)
        move(other, self.game, "UP", 0)
        self.assertEqual(camp_answer(other, self.game, 1).status_code, 200)
        state = move(other, self.game, "RIGHT", 2).json()
        self.assertEqual((state["cell"], state["battle"], state["hero"]["coins"]), ("EMPTY", None, 0))

    def check_bag_potion_with_one_missing_health(self, snapshot, value):
        self.enemy.attacks.update(value=1)
        bag = self.student.inventory.items
        pocket = bag.get(slot="pocket_1")
        selected = bag.create(slot="bag_1", snapshot=snapshot)
        full = self.fight()
        option = next(p for p in full["hero"]["potions"] if p["id"] == selected.pk)
        self.assertEqual((option["name"], option["slot"], option["speed"], option["value"]),
                         (snapshot["name"], "bag_1", 1, value))
        self.act("USE", selected.pk, 409)
        self.assertEqual(self.client.get(self.url).json(), {**full, "event": None})
        wounded = self.act()
        self.assertEqual((wounded["hero"]["health"], wounded["hero"]["max_health"]), (4, 5))
        used = self.act("USE", selected.pk)
        self.assertEqual((used["hero"]["health"], used["battle"]["remaining"], used["steps"]), (5, 1, 18))
        self.assertEqual([p["id"] for p in used["hero"]["potions"]], [pocket.pk])
        self.assertFalse(bag.filter(pk=selected.pk).exists())
        self.assertIn("восстановлено 1 ед. здоровья", used["log"][-1])

    def test_small_potion_heals_last_point_in_one_action_from_bag(self):
        self.check_bag_potion_with_one_missing_health(POTION, 2)

    def test_large_potion_heals_last_point_in_one_action_from_bag(self):
        self.check_bag_potion_with_one_missing_health(LARGE_POTION, 5)

    def test_large_potion_restores_five_points_after_first_health_upgrade(self):
        StudentStats.objects.create(student=self.student, max_health=6)
        Progress.objects.create(assignment=self.game, student=self.student, position=0, visited=[0], wounds=5)
        large = self.student.inventory.items.create(slot="bag_1", snapshot=LARGE_POTION)
        self.assertEqual(self.client.get(self.url).json()["hero"]["health"], 1)
        hero = self.act("USE", large.pk)["hero"]
        self.assertEqual((hero["health"], hero["max_health"]), (6, 6))
        [small] = hero["potions"]
        self.act("USE", small["id"], 409)

    def test_large_potion_outside_combat_keeps_intellect_bonus(self):
        StudentStats.objects.create(student=self.student, intellect=5, max_health=11)
        Progress.objects.create(assignment=self.game, student=self.student, position=0, visited=[0], wounds=10)
        large = self.student.inventory.items.create(slot="bag_1", snapshot=LARGE_POTION)
        hero = self.client.get(self.url).json()["hero"]
        self.assertCountEqual([p["value"] for p in hero["potions"]], [4, 7])
        used = self.act("USE", large.pk)
        self.assertEqual((used["hero"]["health"], used["steps"], used["battle"]), (8, 20, None))
        self.assertFalse(self.student.inventory.items.filter(pk=large.pk).exists())

    def test_use_consumes_only_selected_bag_potion_even_with_legacy_snapshots(self):
        bag = self.student.inventory.items
        first, second = [
            bag.create(slot=slot, snapshot={**POTION, "name": "Зелье здоровья", "action_type": "FULL"})
            for slot in ("bag_1", "bag_2")
        ]
        pocket = bag.get(slot="pocket_1")
        foreign = get_items(self.other.pk)[1]
        state = self.fight()
        self.assertEqual({p["name"] for p in state["hero"]["potions"]}, {POTION["name"]})
        self.assertCountEqual(
            [(p["id"], p["slot"], p["speed"]) for p in state["hero"]["potions"]],
            [(entry.pk, entry.slot, 1) for entry in (pocket, first, second)],
        )
        inventory = self.client.get("/api/inventory/").json()["items"]
        displayed = next(row["item"] for row in inventory if row["id"] == first.pk)
        self.assertEqual(displayed["action_type"], "QUICK")
        self.act("USE", second.pk, 409)
        self.act()
        self.act("USE", foreign.pk, 409)
        used = self.act("USE", second.pk)
        self.assertEqual((used["hero"]["health"], used["battle"]["remaining"]), (4, 1))
        self.assertCountEqual([p["id"] for p in used["hero"]["potions"]], [pocket.pk, first.pk])
        self.act("USE", second.pk, 409)
        used = self.act("USE", first.pk)
        self.assertEqual((used["hero"]["health"], used["battle"]["round"], used["steps"]), (2, 3, 18))
        self.assertEqual([p["id"] for p in used["hero"]["potions"]], [pocket.pk])
        self.assertTrue(InventoryItem.objects.filter(pk=foreign.pk).exists())

    def test_only_healing_potions_can_be_used(self):
        bag = self.student.inventory.items
        bag.filter(slot="pocket_1").update(slot="bag_1", snapshot={**POTION, "effects": []})
        bag.filter(slot="pocket_2").update(slot="pocket_1")
        healing = bag.create(slot="pocket_2", snapshot=POTION)
        self.fight()
        state = self.act()
        self.assertEqual([p["id"] for p in state["hero"]["potions"]], [healing.pk])
        self.act("USE", bag.get(slot="bag_1").pk, 409)
        self.act("USE", bag.get(slot="pocket_1").pk, 409)
        used = self.act("USE", healing.pk)
        self.assertEqual((used["hero"]["health"], used["battle"]["remaining"]), (4, 1))
        self.assertCountEqual(bag.values_list("slot", flat=True), ["bag_1", "right_hand", "pocket_1"])

    def test_no_room_for_bow_forbids_swap_without_spending_an_action(self):
        InventoryItem.objects.create(inventory_id=self.student.pk, snapshot=POTION, slot="bag_2")
        dagger = InventoryItem.objects.get(inventory_id=self.student.pk, slot="pocket_2")
        before = self.fight()
        self.assertEqual(before["hero"]["swaps"], [])
        self.act("SWAP", dagger.pk, 409, hand_id=self.bow)
        self.assertEqual(self.client.get(self.url).json(), {**before, "event": None})

    def test_combat_swap_uses_last_two_bag_slots(self):
        extra = InventoryItem.objects.create(inventory_id=self.student.pk, snapshot=POTION, slot="bag_1")
        [swap] = self.fight()["hero"]["swaps"]
        self.act("SWAP", swap["item_id"], hand_id=self.bow)
        self.assertEqual(InventoryItem.objects.get(pk=self.bow).slot, "bag_2")
        self.assertEqual(InventoryItem.objects.get(pk=extra.pk).slot, "bag_1")

    def test_combat_uses_bonus_bag_slots_for_potions_and_two_handed_swaps(self):
        StudentStats.objects.create(student=self.student, strength=30)
        bag = self.student.inventory.items
        bag.create(slot="bag_2", snapshot=POTION)
        extra = bag.create(slot="bag_4", snapshot=POTION)
        hero = self.fight()["hero"]
        self.assertIn((extra.pk, "bag_4"), [(p["id"], p["slot"]) for p in hero["potions"]])
        [swap] = hero["swaps"]
        self.act("SWAP", swap["item_id"], hand_id=self.bow)
        self.assertEqual(bag.get(pk=self.bow).slot, "bag_5")

    def test_three_armor_pieces_and_last_bag_potion_are_available_in_combat(self):
        for index, part in enumerate(("BODY", "BOOTS", "HELMET"), start=1):
            armor = item("armor", part, "", "ARMOR", "FULL", defense=index, effect=("health", 1))
            InventoryItem.objects.create(inventory_id=self.student.pk, snapshot={**armor, "armor_part": part},
                                         slot=f"armor_{index}")
        extra = InventoryItem.objects.create(inventory_id=self.student.pk, snapshot=POTION, slot="bag_3")
        hero = self.fight()["hero"]
        self.assertEqual((hero["defense"], hero["max_health"]), (6, 8))
        self.assertIn((extra.pk, "bag_3"), [(p["id"], p["slot"]) for p in hero["potions"]])

    def test_unarmed_entry_does_not_spend_steps_or_lock_the_inventory(self):
        move_item(self.student.pk, self.bow, "bag_1")
        self.go("UP")
        self.act("SKIP_CAMP")
        rejected = move(self.client, self.game, "RIGHT", self.revision)
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(self.client.get(self.url).json()["steps"], 19)
        move_item(self.student.pk, self.bow, "right_hand")
        self.assertEqual(self.go("RIGHT")["battle"]["round"], 1)

    def test_swap_uses_one_action_then_dagger_can_attack_and_gear_is_locked(self):
        state = self.fight()
        [swap] = state["hero"]["swaps"]
        dagger = swap["item_id"]
        self.assertTrue(swap["to_bag"])
        self.act("SWAP", dagger, 400)
        self.act("SWAP", dagger, 409, hand_id=dagger)
        self.act("SWAP", self.bow, 409, hand_id=dagger)
        self.act("ATTACK", dagger, 409)
        state = self.act("SWAP", dagger, hand_id=self.bow)
        self.assertEqual((state["hero"]["health"], state["battle"]["remaining"]), (5, 1))
        self.assertEqual(InventoryItem.objects.get(pk=self.bow).slot, "bag_1")
        self.assertEqual(self.client.post("/api/inventory/move/", {
            "id": self.bow, "slot": "right_hand",
        }, content_type="application/json").status_code, 409)
        self.assertEqual(self.client.get(self.url).json(), {**state, "event": None})
        self.act("ATTACK", self.bow, 409)
        state = self.act("ATTACK", dagger)
        self.assertEqual((state["hero"]["health"], state["battle"]["health"]), (2, 4))
        state = self.act("ATTACK", dagger)
        self.assertEqual(state["battle"]["remaining"], 1)
        used = self.act("USE", state["hero"]["potions"][0]["id"])
        self.assertEqual((used["battle"]["round"], used["hero"]["health"]), (3, 1))
        self.assertFalse(self.student.inventory.items.filter(slot="pocket_1").exists())

    def test_guard_then_attack_and_two_small_items_exchange(self):
        self.d20.side_effect = [15, 11]
        dagger = InventoryItem.objects.get(inventory_id=self.student.pk, slot="pocket_2")
        move_item(self.student.pk, dagger.pk, "right_hand")
        shield = InventoryItem.objects.create(inventory_id=self.student.pk, slot="left_hand",
            snapshot=item("shield", "Щит", "", "SHIELD", "QUICK", defense=2))
        knife = InventoryItem.objects.create(inventory_id=self.student.pk, slot="pocket_2",
            snapshot=item("dagger", "Нож", "", "WEAPON", "QUICK", damage=1))
        state = self.fight()
        self.assertEqual(state["hero"]["shields"][0]["value"], 2)
        self.act("GUARD", dagger.pk, 409)
        guarded = self.act("GUARD", shield.pk)
        self.assertEqual(guarded["hero"]["defense"], 2)
        self.assertEqual(guarded["battle"]["remaining"], 1)
        state = self.act("ATTACK", dagger.pk)
        self.assertEqual((state["hero"]["health"], state["hero"]["defense"]), (4, 0))
        state = self.act("SWAP", knife.pk, hand_id=dagger.pk)
        dagger.refresh_from_db()
        self.assertEqual(dagger.slot, "pocket_2")
        self.assertEqual(state["hero"]["weapons"][0]["id"], knife.pk)
        self.assertEqual(state["battle"]["remaining"], 1)

    def test_large_armor_effect_and_damage_survive_reload(self):
        for slot in ("armor_1", "armor_2"):
            armor = item("armor", "Наруч", "", "ARMOR", "FULL", effect=("health", 1_500_000_000))
            InventoryItem.objects.create(inventory_id=self.student.pk, snapshot=armor, slot=slot)
        self.enemy.attacks.update(value=1_200_000_000, speed=1)
        self.assertEqual(self.fight()["hero"]["health"], 3_000_000_005)
        self.act()
        self.assertEqual(self.client.get(self.url).json()["hero"]["health"], 600_000_005)

    @patch("expeditions.game.current_time")
    def test_lethal_damage_returns_to_camp_and_resets_the_fight(self, clock):
        boundary = datetime(2026, 12, 31, 20, tzinfo=UTC)
        clock.return_value = boundary - timedelta(seconds=1)
        self.enemy.attacks.update(value=5, speed=1)
        StudentStats.objects.create(student=self.student, intellect=20)
        before = self.fight()
        self.assertEqual([cell["index"] for cell in before["memory"]], [0, 3, 4])
        state = self.act()
        self.assertEqual(state["event"], "DEATH")
        self.assertEqual(state["memory"], [{"index": 4, "path": 0}])
        self.assertTrue(state["respawn_pending"])
        self.assertEqual((state["position"], state["hero"]["health"], state["directions"]), (4, 0, []))
        self.assertIsNone(state["battle"])
        self.assertIsNone(state["encounter"])
        self.assertEqual(self.client.get(self.url).json(), {**state, "event": None, "rolls": []})
        self.assertEqual(move(self.client, self.game, "LEFT", self.revision).status_code, 409)
        self.act(status=409)
        self.act("RESPAWN", item=self.bow, status=400)
        self.act("RESPAWN", revision=self.revision - 1, status=409)
        state = self.act("RESPAWN")
        self.assertEqual(state["event"], "RESPAWN")
        self.assertFalse(state["respawn_pending"])
        self.act("RESPAWN", status=409)
        self.assertEqual(state["facing"], "UP")
        self.assertEqual(self.client.get(self.url).json()["facing"], "UP")
        self.assertEqual((state["position"], state["checkpoint"], state["hero"]["health"]), (3, 3, 5))
        self.assertEqual(state["memory"], [{"index": 3, "path": 0}])
        self.assertEqual(state["visited"], before["visited"])
        self.assertEqual(state["hero"]["intellect"], 20)
        self.assertFalse(state["camp_pending"])
        self.assertFalse(self.client.get(self.url).json()["camp_pending"])
        self.assertEqual((state["moves"], state["steps"]), (2, 18))
        self.assertIsNone(state["battle"])
        self.assertFalse(MonsterReward.objects.exists())
        self.assertEqual(state["movement_locked_until"], "2027-01-01T00:00:00+04:00")
        self.assertFalse(state["directions"])
        self.assertEqual(move(self.client, self.game, "RIGHT", self.revision).status_code, 409)
        self.assertEqual(self.client.get(self.url).json(), {**state, "event": None})
        clock.return_value = boundary
        ready = self.client.get(self.url).json()
        self.assertIsNone(ready["movement_locked_until"])
        self.assertIn("RIGHT", ready["directions"])
        again = self.go("RIGHT")
        self.assertEqual(again["battle"]["health"], 5)
        self.assertEqual(again["memory"], [{"index": 3, "path": 8}, {"index": 4, "path": 4}])

    @patch("expeditions.game.current_time")
    def test_lock_follows_student_across_maps_and_late_confirmation_does_not_extend_it(self, clock):
        boundary = datetime(2026, 12, 31, 20, tzinfo=UTC)
        clock.return_value = boundary - timedelta(microseconds=1)
        self.enemy.attacks.update(value=5, speed=1)
        self.fight()
        death = self.act()
        self.assertEqual(death["movement_locked_until"], "2027-01-01T00:00:00+04:00")
        # У другого ученика ограничений нет, даже пока проигравший не нажал кнопку.
        self.assertEqual(move(bearer_client(self.other), self.game).status_code, 200)
        second = assign(StudyGroup.objects.create(name="Вторая группа"))
        Membership.objects.create(student=self.student, group=second.group)
        self.client = bearer_client(self.student)
        entered = start(self.client, second).json()
        self.assertEqual(entered["movement_locked_until"], death["movement_locked_until"])
        self.assertEqual(entered["directions"], [])
        self.assertEqual(move(self.client, second).status_code, 409)
        self.assertEqual(self.client.get(path(second)).json(), entered)
        clock.return_value = boundary
        self.assertTrue(self.client.get(self.url).json()["respawn_pending"])
        returned = self.act("RESPAWN")
        self.assertIsNone(returned["movement_locked_until"])
        self.assertIn("RIGHT", returned["directions"])
        self.assertEqual(move(self.client, second).status_code, 200)

    def test_death_before_first_camp_returns_to_start_including_last_step(self):
        StudentStats.objects.create(student=self.student, intellect=20)
        maze = self.game.maze
        maze.placements = [cell for cell in maze.placements if cell["type"] != "CAMP"]
        maze.save(update_fields=["placements"])
        self.enemy.attacks.update(value=10, speed=1)
        StepBalance.objects.filter(student=self.student).update(steps=2)
        self.fight()
        self.assertTrue(self.act()["respawn_pending"])
        # Поражение до обновления могло оставить старый маршрут до подтверждения.
        Progress.objects.filter(student=self.student).update(trail=[[0, 1], [3, 10], [4, 4]])
        end = self.act("RESPAWN")
        self.assertEqual((end["position"], end["cell"], end["steps"]), (0, "START", 0))
        self.assertEqual(end["memory"], [{"index": 0, "path": 0}])
        self.assertEqual(self.client.get(self.url).json()["memory"], end["memory"])
        self.assertEqual(end["facing"], "UP")
        self.assertIsNone(end["checkpoint"])
        self.assertEqual(end["visited"], [0, 3, 4])

    @patch("expeditions.tactics.choose", side_effect=[0, 1, 2, 3, 0])
    def test_equipment_attack_sequence_and_one_hit_shield(self, choose):
        self.d20.side_effect = [15, 11, 12, 15]
        get_items(self.student.pk)
        for slot in ("armor_1", "armor_2"):
            armor = item("armor", "Наруч", "", "ARMOR", "FULL", defense=1)
            InventoryItem.objects.create(inventory_id=self.student.pk, snapshot=armor, slot=slot)
        self.enemy.attacks.update(speed=1)
        self.enemy.attacks.create(effect="DEFENSE", value=3, speed=1)
        self.enemy.attacks.create(effect="HEAL", value=1, speed=1)
        self.enemy.attacks.create(effect="POISON", value=2, speed=1)
        state = self.fight()
        self.assertEqual(state["hero"]["defense"], 2)
        bow = next(w["id"] for w in state["hero"]["weapons"] if w["value"] == 2)
        state = self.act("ATTACK", bow)
        self.assertEqual((state["hero"]["health"], state["battle"]["defense"]), (4, 3))
        state = self.act("ATTACK", bow)
        self.assertEqual((state["battle"]["health"], state["battle"]["defense"]), (3, 0))
        self.assertEqual((state["hero"]["health"], state["battle"]["attack_index"]), (2, 0))

    def test_chest_is_optional_and_rewards_can_be_spent_at_merchant(self):
        self.enterContext(patch("expeditions.chests.randbelow", return_value=9999))
        StudentStats.objects.create(student=self.student, max_health=11)
        state = self.fight()
        bow = next(w for w in state["hero"]["weapons"] if w["value"] == 2)
        self.act("ATTACK", bow["id"])
        self.act("ATTACK", bow["id"])
        self.act()
        self.assertTrue(self.go("DOWN")["can_open"])
        self.assertEqual(self.go("RIGHT")["cell"], "MERCHANT")
        self.go("LEFT")
        self.act("OPEN", None)
        self.act("OPEN", None, 409)
        self.assertEqual(self.client.get(self.url).json()["encounter"]["kind"], "MIMIC")
        win = self.act()
        self.assertEqual((win["hero"]["coins"], win["hero"]["loot"]), (9, None))
        arrival = self.go("RIGHT")
        self.assertEqual(set(arrival["shop"]), {"buy", "resets_at"})
        prize = self.student.inventory.items.get(slot="bag_1")
        self.act("SELL", prize.pk, 400)
        self.assertEqual(self.client.get(self.url).json(), {**arrival, "event": None})
        bought = self.act("BUY", self.prize.pk)
        self.assertEqual((bought["hero"]["coins"], bought["facing"]), (5, "RIGHT"))
        self.assertTrue(self.student.inventory.items.filter(pk=prize.pk).exists())
        self.assertFalse(self.go("LEFT")["can_open"])
        self.assertEqual(self.go("UP")["cell"], "EMPTY")
        self.assertEqual(MonsterReward.objects.count(), 2)

    def test_images_are_scoped_to_the_current_cell(self):
        StudentStats.objects.create(student=self.student, max_health=11)
        with TemporaryDirectory() as root, override_settings(MEDIA_ROOT=root):
            self.enemy.image.save("enemy.png", ContentFile(b"enemy"))
            self.prize.image.save("prize.png", ContentFile(b"prize"))
            portrait = self.url + "enemy-image/"
            offer = self.url + f"offer-image/{self.prize.pk}/"
            self.assertEqual(self.client.get(portrait).status_code, 404)
            state = self.fight()
            self.assertTrue(state["encounter"]["has_image"])
            self.assertEqual(b"".join(self.client.get(portrait).streaming_content), b"enemy")
            self.assertEqual(self.client.get(offer).status_code, 404)
            for _ in range(3):
                self.act("ATTACK", state["hero"]["weapons"][0]["id"])
            self.assertEqual(self.client.get(portrait).status_code, 404)
            self.go("DOWN")
            self.go("RIGHT")
            self.assertEqual(b"".join(self.client.get(offer).streaming_content), b"prize")
            self.assertEqual(bearer_client(self.other).get(offer).status_code, 404)
            self.prize.is_active = False
            self.prize.save()
            self.assertEqual(self.client.get(offer).status_code, 404)
