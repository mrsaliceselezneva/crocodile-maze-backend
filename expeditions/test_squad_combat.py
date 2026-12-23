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
        return squad_fight(
            self.team, self.team[index], self.enemy, action, item, None,
            self.now + timedelta(seconds=seconds), PilotCounters(),
        )

    def check_turn(self, turn, *, health=5, seconds=60):
        for member in self.team:
            state = member.battle
            self.assertEqual(state["squad_turn"], self.ids[turn])
            self.assertEqual(state["squad_until"], (self.now + timedelta(seconds=seconds)).isoformat())
            self.assertEqual((state["home"], state["health"]), (7, health))
            self.assertEqual(member.log, self.team[0].log)

    def test_initiative_and_single_response_per_turn_with_reload(self):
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
        self.assertEqual([p.wounds for p in self.team], [0, 2, 2])
        self.act(0, "END_TURN", seconds=13)
        self.check_turn(1, health=1, seconds=73)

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
        self.assertEqual(self.act(0), "DEATH")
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
        self.assertEqual(self.team[0].wounds, 2)
        self.assertEqual(self.act(1, "FLEE"), "FLEE")
        self.assertEqual(self.team.pop(1).battle, {})
        self.check_turn(2)
        self.assertEqual(self.team[0].battle["squad_order"], [self.ids[0], self.ids[2]])
        self.assertFalse(MonsterReward.objects.exists())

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
            self.assertEqual(self.act(0, "END_TURN"), "VICTORY")
            self.begin()
            self.assertEqual(self.act(0), "VICTORY")
            roll.assert_called_once()
        self.assertEqual(self.game.looted_mimics, [7])
        self.assertEqual(MonsterReward.objects.count(), 2)
        self.assertEqual(InventoryItem.objects.filter(snapshot__id=prize.pk).count(), 1)
