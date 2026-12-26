from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from catalog.rewards import MonsterLoot, monster_loot
from catalog.starter_catalog import ITEMS
from core.management_api import StateConflict
from inventory.models import BAG, Inventory, InventoryItem, PendingLoot
from inventory.services import get_items, move_item
from inventory.starter import POTION

from .combat import fight
from .models import AutomaticGrant, Progress, StudentStats, StudyGroup
from .pilot import PilotCounters
from .squad_combat import squad_fight, start_battle, trim_order
from .test_game import assign, student


class SquadCombatTests(TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 21, 14, tzinfo=UTC)
        group = StudyGroup.objects.create(name="Лес", allow_squads=True)
        self.game = assign(group)
        self.team = [
            Progress.objects.create(assignment=self.game, student=student(name, group), position=4)
            for name in ("ash", "oak", "fir")
        ]
        self.ids = [p.student_id for p in self.team]
        self.bows = [get_items(uid)[0].pk for uid in self.ids]
        self.enemy = MonsterTemplate.objects.create(name="Волк", health=5, coins=2, intelligence="STATIC")
        self.attack = self.enemy.attacks.create(effect="DAMAGE", value=2, speed=2)
        self.d20 = self.enterContext(patch("expeditions.dice.randint", return_value=15))

    def begin(self, ambush=False):
        return start_battle(self.team, self.enemy, 7, self.now, monster_first=ambush)

    def act(self, index, action="ATTACK", item=None, seconds=0):
        if action == "ATTACK" and item is None:
            item = self.bows[index]
        self.result = squad_fight(
            self.team, self.team[index], self.enemy, action, item, None,
            self.now + timedelta(seconds=seconds), PilotCounters(),
        )
        return self.result.event

    def check_turn(self, turn, *, health=5, seconds=60):
        for member in self.team:
            state = member.battle
            self.assertEqual(state["squad_turn"], self.ids[turn])
            self.assertEqual(state["squad_until"], (self.now + timedelta(seconds=seconds)).isoformat())
            self.assertEqual((state["home"], state["health"]), (7, health))
            self.assertEqual(member.log, self.team[0].log)

    def test_initiative_and_one_rotating_response_per_round_with_reload(self):
        StudentStats.objects.create(student_id=self.ids[1], dexterity=4)
        self.d20.side_effect = [11, 10, 12]
        self.assertFalse(self.begin())
        self.d20.side_effect = None
        self.check_turn(1)
        self.assertEqual(self.team[0].battle["squad_order"], [self.ids[i] for i in (1, 2, 0)])
        with self.assertRaises(StateConflict):
            self.act(0)
        self.assertEqual(self.act(1, seconds=4), "ATTACK")
        self.check_turn(2, health=3, seconds=64)
        for member in self.team:
            member.save()
            member.refresh_from_db()
            member.assignment = self.game
        self.act(2, seconds=12)
        self.check_turn(0, health=1, seconds=72)
        self.assertEqual([p.wounds for p in self.team], [0, 0, 0])
        self.assertEqual([p.battle["round"] for p in self.team], [1, 1, 1])
        self.act(0, "END_TURN", seconds=13)
        self.check_turn(1, health=1, seconds=73)
        self.assertEqual([p.wounds for p in self.team], [0, 2, 0])
        for expected, number in (([0, 2, 2], 3), ([2, 2, 2], 4), ([2, 4, 2], 5)):
            for index in (1, 2, 0):
                self.act(index, "END_TURN")
            self.assertEqual([p.wounds for p in self.team], expected)
            self.assertEqual([p.battle["round"] for p in self.team], [number] * 3)

    @patch("expeditions.combat.randrange", return_value=0)
    def test_dagger_attack_keeps_turn_until_dodge(self, roll):
        dagger = InventoryItem.objects.get(inventory_id=self.ids[0], slot="pocket_2")
        move_item(self.ids[0], dagger.pk, "right_hand")
        self.begin()
        self.act(0, "ATTACK", dagger.pk)
        self.check_turn(0, health=4)
        self.assertEqual([p.battle["remaining"] for p in self.team], [1, 2, 2])
        self.act(0, "DODGE")
        self.check_turn(1, health=4)
        roll.assert_not_called()
        self.act(1, "END_TURN")
        self.act(2, "END_TURN")
        self.assertEqual([p.wounds for p in self.team], [0, 0, 0])
        self.assertTrue(self.team[0].turn_rolls[0]["dodged"])
        roll.assert_called_once_with(100)

    def test_personal_dodge_and_timeout_without_reply(self):
        self.begin()
        self.act(0, "DODGE", seconds=9)
        self.check_turn(0, seconds=69)
        self.assertEqual([p.battle["remaining"] for p in self.team], [1, 2, 2])
        self.assertEqual([p.battle["dodging"] for p in self.team], [True, False, False])
        with self.assertRaises(StateConflict):
            self.act(2, "SKIP", seconds=68)
        with self.assertRaises(StateConflict):
            self.act(0, "SKIP", seconds=69)
        self.assertEqual(self.act(2, "SKIP", seconds=69), "SKIP")
        self.check_turn(1, seconds=129)
        for member in self.team:
            self.assertFalse(member.battle["dodging"])
            self.assertEqual((member.wounds, member.battle["remaining"], member.turn_rolls), (0, 2, []))
        with self.assertRaises(StateConflict):
            self.act(2, "SKIP", seconds=69)
        self.act(2, "SKIP", seconds=129)
        self.act(1, "SKIP", seconds=189)
        self.assertEqual([p.wounds for p in self.team], [2, 0, 0])
        self.check_turn(0, seconds=249)

    def test_companion_actions_are_personal_and_do_not_extend_the_deadline(self):
        self.team[0].companion = self.team[1].companion = "SKELETON"
        self.team[2].companion = "ENT"
        self.begin()
        self.assertEqual([member.wounds for member in self.team], [1, 1, 0])
        with self.assertRaises(StateConflict):
            self.act(1, "COMPANION_ATTACK")
        self.act(0, "COMPANION_GUARD", seconds=5)
        self.act(0, "COMPANION_ATTACK", seconds=10)
        self.check_turn(0, health=4)
        self.assertEqual([p.battle["remaining"] for p in self.team], [2, 2, 2])
        self.assertEqual([p.battle["companion_remaining"] for p in self.team], [0, 2, 2])
        self.assertEqual([p.battle["guard"] for p in self.team], [1, 0, 0])
        self.assertEqual([member.wounds for member in self.team], [3, 1, 0])
        with self.assertRaises(StateConflict):
            self.act(0, "COMPANION_ATTACK")
        self.act(1, "SKIP", seconds=60)
        self.assertEqual(self.team[0].battle["companion_remaining"], 2)
        self.assertEqual(self.team[0].battle["guard"], 0)
        self.act(1, "COMPANION_ATTACK", seconds=65)
        self.check_turn(1, health=3, seconds=120)
        self.assertEqual([member.wounds for member in self.team], [3, 2, 0])

    def test_ambush_entry_cost_precedes_enemy_attack_and_applies_to_survivors(self):
        self.team[0].companion = self.team[1].companion = "SKELETON"
        self.team[0].wounds = 2
        self.assertTrue(self.begin(ambush=True))
        self.assertEqual([member.wounds for member in self.team], [5, 1, 0])
        self.assertEqual(self.team.pop(0).companion, "")
        self.assertEqual(self.act(0, "COMPANION_ATTACK"), "COMPANION_ATTACK")
        self.assertEqual(self.team[0].wounds, 2)

    def test_quick_attacks_are_one_full_enemy_turn_after_ambush_and_after_each_circle(self):
        self.attack.value = 1
        self.attack.speed = 1
        self.attack.save()
        self.begin(ambush=True)
        self.assertEqual([p.wounds for p in self.team], [2, 0, 0])
        self.act(0, "END_TURN")
        self.act(1, "END_TURN")
        self.assertEqual([p.wounds for p in self.team], [2, 0, 0])
        self.act(2, "END_TURN")
        self.assertEqual([p.wounds for p in self.team], [4, 0, 0])
        self.assertEqual([p.battle["round"] for p in self.team], [2, 2, 2])
        self.assertEqual([r["side"] for r in self.team[2].turn_rolls], ["MONSTER", "MONSTER"])

    def test_round_expires_defenses_for_everyone_and_ticks_each_poison_once(self):
        self.team[0].companion = self.team[1].companion = "ENT"
        self.begin()
        self.team[0].battle["enemy_effects"] = ["POISON"]
        self.team[1].battle["hero_effects"] = ["BONE", "COLD", "POISON"]
        for index in (0, 1):
            self.act(index, "COMPANION_GUARD")
            self.act(index, "END_TURN")
        self.assertEqual([p.battle["guard"] for p in self.team], [2, 2, 0])
        self.assertEqual([p.wounds for p in self.team], [0, 1, 0])
        self.check_turn(2)
        self.act(2, "END_TURN")
        self.assertEqual(self.team[0].turn_rolls[0]["target"], 12)
        self.assertEqual([p.wounds for p in self.team], [2, 1, 0])
        self.assertTrue(all(not p.battle["guard"] and not p.battle["hero_effects"] for p in self.team))
        self.check_turn(0, health=4)
        for index in range(3):
            self.act(index, "END_TURN")
        self.assertEqual([p.wounds for p in self.team], [2, 3, 0])
        self.check_turn(0, health=4)

    def test_skip_can_kill_poisoned_last_hero_without_canceling_response(self):
        self.begin()
        self.team[2].battle["hero_effects"] = ["POISON"]
        self.team[2].wounds = 4
        self.act(0, "END_TURN")
        self.act(1, "END_TURN")
        self.assertEqual(self.act(0, "SKIP", seconds=60), "SKIP")
        self.assertEqual(self.result.departures, {self.ids[2]: "DEATH"})
        self.assertEqual([p.wounds for p in self.team], [2, 0, 5])
        self.assertTrue(self.team.pop().respawn_pending)
        self.check_turn(0, seconds=120)

    @patch("expeditions.combat.randrange", return_value=0)
    def test_defense_belongs_to_one_player_and_expires_on_timeout(self, roll):
        self.begin()
        self.act(0, "DEFEND")
        self.assertEqual([p.battle["guard"] for p in self.team], [3, 0, 0])
        self.assertEqual(self.act(1, "SKIP", seconds=61), "SKIP")
        self.assertFalse(any(p.battle.get("defending") or p.battle["guard"] for p in self.team))
        self.assertEqual(self.team[0].battle["defense_gain"], 0)
        roll.assert_called_once_with(100)

    def test_effects_on_enemy_shared_but_mana_and_hero_effects_personal(self):
        self.begin()
        for slot, key in enumerate(("luck", "fear"), 1):
            spell = InventoryItem.objects.create(
                inventory_id=self.ids[0], slot=f"spell_{slot}",
                snapshot={**ITEMS[key], "id": None, "illustration": None},
            )
            self.act(0, "CAST", spell.pk)
        self.check_turn(0)
        self.assertEqual([p.battle["hero_effects"] for p in self.team], [["LUCK"], [], []])
        self.assertTrue(all(p.battle["enemy_effects"] == ["FEAR"] for p in self.team))
        self.assertGreater(self.team[0].mana_spent, 0)
        self.assertEqual(self.team[1].mana_spent, 0)
        self.act(0, "END_TURN")
        self.check_turn(1)
        self.assertTrue(all(p.battle["enemy_effects"] == ["FEAR"] for p in self.team))
        self.act(1, "END_TURN")
        self.act(2, "END_TURN")
        self.assertEqual(self.team[0].wounds, 0)
        self.assertTrue(all(not p.battle["enemy_effects"] for p in self.team))
        self.assertEqual(self.team[0].battle["hero_effects"], ["LUCK"])

    def test_lethal_ambush_hits_only_initiator_and_survivors_can_win(self):
        self.team[0].wounds = 4
        self.d20.side_effect = [10, 11, 12, 15]
        self.assertTrue(self.begin(ambush=True))
        self.d20.side_effect = None
        self.assertEqual(self.team[0].battle, {"defeated": True})
        self.assertEqual([p.wounds for p in self.team], [5, 0, 0])
        self.team = self.team[1:]
        self.check_turn(2)
        self.assertEqual(self.team[0].battle["squad_order"], [self.ids[2], self.ids[1]])
        self.act(1, item=self.bows[2])
        self.check_turn(1, health=3)
        self.act(0, item=self.bows[1])
        self.assertEqual(self.act(1, item=self.bows[2]), "VICTORY")
        self.assertEqual(list(Inventory.objects.order_by("pk").values_list("coins", flat=True)), [0, 1, 1])

    def test_lethal_reply_preserves_last_hit_and_remaining_player_finishes_solo(self):
        self.team = self.team[:2]
        self.team[0].wounds = 4
        self.begin()
        self.assertEqual(self.act(0), "ATTACK")
        self.assertEqual(self.act(1, "END_TURN"), "END_TURN")
        self.assertEqual(self.result.departures, {self.ids[0]: "DEATH"})
        dead, live = self.team
        self.assertTrue(dead.respawn_pending)
        self.assertEqual((live.wounds, live.battle["health"], live.battle["remaining"]), (0, 3, 2))
        self.assertNotIn("squad_order", live.battle)
        self.d20.return_value = 20
        self.assertEqual(fight(live, self.enemy, "ATTACK", self.bows[1], None), "VICTORY")
        self.assertEqual(MonsterReward.objects.get().player_id, live.student_id)

    @patch("expeditions.combat.randrange", side_effect=[99, 0])
    def test_only_successful_escape_removes_the_actor(self, roll):
        self.begin()
        self.assertEqual(self.act(0, "FLEE"), "FLEE")
        self.check_turn(1)
        self.assertEqual(self.team[0].wounds, 0)
        self.assertEqual(self.act(1, "FLEE"), "FLEE")
        self.assertEqual(self.team.pop(1).battle, {})
        self.check_turn(2)
        self.assertEqual(self.team[0].battle["squad_order"], [self.ids[0], self.ids[2]])
        self.act(1, "END_TURN")
        self.assertEqual(self.team[0].wounds, 2)
        self.assertFalse(MonsterReward.objects.exists())

    @patch("expeditions.combat.randrange", return_value=0)
    def test_first_fighter_escaping_passes_target_to_next_without_early_reply(self, roll):
        self.begin()
        self.act(0, "FLEE")
        self.assertEqual(self.result.departures, {self.ids[0]: "FLEE"})
        self.team.pop(0)
        self.check_turn(1)
        self.act(0, "END_TURN")
        self.assertEqual([p.wounds for p in self.team], [0, 0])
        self.act(1, "END_TURN")
        self.assertEqual([p.wounds for p in self.team], [2, 0])
        self.check_turn(1)
        roll.assert_called_once_with(100)

    @patch("expeditions.combat.randrange", return_value=0)
    def test_last_hero_escapes_while_remaining_player_wins_by_poison(self, roll):
        self.team = self.team[:2]
        self.enemy.health = 1
        self.enemy.save()
        self.begin()
        self.team[0].battle["enemy_effects"] = ["POISON"]
        self.act(0, "END_TURN")
        self.assertEqual(self.act(1, "FLEE"), "FLEE")
        self.assertTrue(self.result.victory)
        self.assertEqual(self.result.departures, {self.ids[1]: "FLEE"})
        self.assertEqual(MonsterReward.objects.get().player_id, self.ids[0])
        self.assertEqual([p.after_victory for p in self.team], [True, False])
        roll.assert_called_once_with(100)

    def test_teacher_removes_participant_with_or_without_the_turn(self):
        self.begin()
        later = self.now + timedelta(seconds=40)
        trim_order(self.team[:2], later)
        self.assertEqual(self.team[0].battle["squad_until"], (self.now + timedelta(seconds=60)).isoformat())
        self.team[0].battle = self.team[1].battle = {}
        self.team[2].battle = {}
        self.begin()
        self.team = self.team[1:]
        trim_order(self.team, later)
        self.check_turn(1, seconds=100)
        trim_order(self.team[:1], later)
        self.assertNotIn("squad_turn", self.team[0].battle)
        self.assertEqual(self.team[0].battle["health"], 5)

    def test_removing_final_player_preserves_single_pending_response_even_after_dissolution(self):
        self.begin()
        self.act(0, "END_TURN")
        self.act(1, "END_TURN")
        self.team.pop()
        trim_order(self.team, self.now)
        self.assertEqual(self.act(0), "END_TURN")
        self.assertEqual([p.wounds for p in self.team], [2, 0])
        self.check_turn(0)
        self.assertEqual(self.act(0), "ATTACK")
        self.check_turn(1, health=3)
        self.team.pop()
        trim_order(self.team, self.now)
        hero = self.team[0]
        self.assertEqual(fight(hero, self.enemy, "ATTACK", self.bows[0], None), "END_TURN")
        self.assertEqual((hero.wounds, hero.battle["health"]), (4, 3))
        self.d20.return_value = 20
        self.assertEqual(fight(hero, self.enemy, "ATTACK", self.bows[0], None), "VICTORY")

    def test_one_boss_victory_with_uneven_shares_and_pending_loot_for_one_partner(self):
        prize = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", is_equippable=True, equipment_slot="hands", damage=2,
        )
        self.enemy = MonsterTemplate.objects.create(
            name="Хранитель", intelligence="BOSS", intellect=10, radius=2,
            health=1, coins=2, points=7, drop_item=prize,
        )
        for slot in BAG:
            InventoryItem.objects.create(inventory_id=self.ids[1], slot=slot, snapshot=POTION)
        self.begin()
        with (
            patch("expeditions.squad_combat.choice", return_value=self.team[1]),
            patch("expeditions.squad_combat.sample", side_effect=[[self.team[0], self.team[2]], [self.team[2]]]),
        ):
            self.assertEqual(self.act(0), "VICTORY")
        with self.assertRaises(StateConflict):
            self.act(0)
        self.assertTrue(all(not p.battle and p.log == self.team[0].log for p in self.team))
        self.assertEqual(sorted(Inventory.objects.values_list("coins", flat=True)), [0, 1, 1])
        self.assertEqual(sorted(StudentStats.objects.values_list("points", flat=True)), [2, 2, 3])
        self.assertCountEqual(
            AutomaticGrant.objects.filter(source="VICTORY").values_list("student_id", "resource", "amount"),
            [(self.ids[0], "POINTS", 2), (self.ids[1], "POINTS", 2), (self.ids[2], "POINTS", 3),
             (self.ids[0], "COINS", 1), (self.ids[2], "COINS", 1)],
        )
        reward = MonsterReward.objects.get()
        self.assertEqual((reward.player_id, reward.coins, reward.points), (self.ids[1], 2, 7))
        self.assertEqual(reward.shares.count(), 3)
        self.assertEqual(monster_loot(player_id=self.ids[0]), MonsterLoot(1, {}, 2))
        self.assertEqual(monster_loot(player_id=self.ids[1]), MonsterLoot(0, {prize.pk: 1}, 2))
        self.assertEqual(monster_loot(player_id=self.ids[2]), MonsterLoot(1, {}, 3))
        self.assertEqual(PendingLoot.objects.get().progress_id, self.team[1].pk)
        self.assertTrue(self.team[1].log[-1].startswith(self.team[1].student.username + " · "))
        self.assertFalse(InventoryItem.objects.filter(snapshot__id=prize.pk).exists())

    def test_poison_kills_mimic_and_its_drop_can_only_happen_once(self):
        prize = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", is_equippable=True, equipment_slot="hands", damage=2,
        )
        self.enemy = MonsterTemplate.objects.create(name="Сундук", kind="MIMIC", health=1, drop_item=prize, coins=3)
        with patch("catalog.rewards.randbelow", return_value=0) as roll:
            self.begin()
            self.team[0].battle["enemy_effects"] = ["POISON"]
            self.act(0, "END_TURN")
            self.act(1, "END_TURN")
            self.assertEqual(self.act(2, "END_TURN"), "VICTORY")
            self.begin()
            self.assertEqual(self.act(0), "VICTORY")
            roll.assert_called_once()
        self.assertEqual(self.game.looted_mimics, [7])
        self.assertEqual(MonsterReward.objects.count(), 2)
        self.assertEqual(InventoryItem.objects.filter(snapshot__id=prize.pk).count(), 1)
