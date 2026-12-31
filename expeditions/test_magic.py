from datetime import timedelta
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from catalog.models import MonsterReward, MonsterTemplate
from catalog.starter_catalog import ITEMS
from inventory.models import InventoryItem
from inventory.services import get_items
from inventory.starter import LARGE_MANA_POTION
from users.testing import bearer_client

from . import magic
from .game_rules import midnight
from .models import Progress, StudentStats, StudyGroup
from .test_game import assign, move, path, student


class MagicTests(TestCase):
    def setUp(self):
        group = StudyGroup.objects.create(name="Свитки")
        self.user = student("wizard", group, steps=20)
        self.api = bearer_client(self.user)
        self.game = assign(group)
        self.url = path(self.game)
        self.monster = MonsterTemplate.objects.create(
            name="Гарпия", health=40, coins=5, intelligence="STATIC", strength=4, dexterity=4, intellect=4,
        )
        self.attack = self.monster.attacks.create(effect="DAMAGE", value=2, speed=2)
        maze = self.game.maze
        maze.placements.append({"index": 4, "type": "MONSTER", "monster_id": self.monster.pk})
        maze.save(update_fields=["placements"])
        self.bow = get_items(self.user.pk)[0]
        self.stats = StudentStats.objects.create(student=self.user, max_mana=12, max_health=20)
        self.roll = self.enterContext(patch("expeditions.dice.randint", return_value=15))
        self.revision = 0

    def add(self, key, slot="spell_1"):
        data = {**ITEMS[key], "id": None, "illustration": None} if isinstance(key, str) else key
        return InventoryItem.objects.create(inventory_id=self.user.pk, slot=slot, snapshot=data).pk

    def enter(self):
        self.assertTrue(move(self.api, self.game, "UP", 0).json()["camp_pending"])
        self.revision = 1
        self.act("SAVE_CAMP")
        r = move(self.api, self.game, "RIGHT", self.revision)
        self.assertEqual(r.status_code, 200, r.content)
        self.revision += 1
        return r.json()

    def act(self, action, item=None, expected=200, revision=None):
        data = {"action": action, "revision": self.revision if revision is None else revision}
        if item is not None:
            data["item_id"] = item
        r = self.api.post(self.url + "action/", data, content_type="application/json")
        self.assertEqual(r.status_code, expected, r.content)
        if expected == 200:
            self.revision += 1
        return r.json()

    def test_guidance_cannot_be_cast_in_combat(self):
        star = self.add("guidance")
        before = self.enter()
        self.act("CAST", star, 409)
        self.act("GUIDANCE", star, 409)
        self.assertEqual(self.api.get(self.url).json()["hero"]["mana"], before["hero"]["mana"])

    def test_book_only_casts_cost_mana_even_on_miss_without_spending_actions(self):
        spell = self.add("phoenix")
        self.act("CAST", spell, 409)
        self.act("END_TURN", expected=409)
        state = self.enter()
        self.assertEqual(state["hero"]["spells"][0]["speed"], 0)
        self.act("CAST", self.bow.pk, 409)
        self.act("ATTACK", spell, 409)
        self.roll.return_value = 1
        before = self.revision
        miss = self.act("CAST", spell)
        self.assertEqual((miss["hero"]["mana"], miss["battle"]["remaining"], miss["rolls"][0]["damage"]), (8, 2, 0))
        self.assertEqual(miss["battle"]["enemy_effects"], [])
        self.act("CAST", spell, 409, revision=before)
        self.roll.return_value = 15
        hit = self.act("CAST", spell)
        self.assertEqual((hit["battle"]["defense"], hit["battle"]["enemy_effects"]), (-2, ["FIRE"]))
        self.assertEqual(self.act("CAST", spell)["hero"]["mana"], 0)
        self.act("CAST", spell, 409)
        self.assertTrue(InventoryItem.objects.filter(pk=spell).exists())
        self.assertEqual(self.api.get("/api/game/stats/").json()["mana"], 0)
        result = self.act("ATTACK", self.bow.pk)
        self.assertEqual(result["rolls"][0]["target"], 8)
        self.assertEqual(result["battle"]["enemy_effects"], [])

    def test_echo_spends_one_attack_persists_until_weapon_and_repeats_a_fresh_die(self):
        echo = self.add("echo")
        star = self.add("star", "spell_3")
        self.enter()
        self.assertEqual(self.act("CAST", echo)["rolls"], [])
        self.act("CAST", echo, 409)
        self.act("CAST", star)
        self.assertIn("ECHO", self.act("END_TURN")["battle"]["hero_effects"])
        self.roll.side_effect = [1, 20, 1]
        state = self.act("ATTACK", self.bow.pk)
        self.assertEqual([r["face"] for r in state["rolls"]], [1, 20, 1])
        self.assertEqual(state["battle"]["hero_effects"], [])
        self.assertEqual(state["hero"]["mana"], 6)
        self.assertEqual(state["steps"], 18)

    def test_modifiers_and_forced_faces_bind_to_the_next_roll_of_the_correct_side(self):
        lucky = self.add("luck")
        bad = self.add("jinx", "spell_2")
        crit = self.add("crit", "spell_3")
        self.enter()
        self.act("CAST", lucky)
        self.act("CAST", crit, 409)
        self.act("CAST", bad)
        self.roll.return_value = 8
        self.assertEqual(self.api.get(self.url).json()["battle"]["hero_effects"], ["LUCK"])
        state = self.act("ATTACK", self.bow.pk)
        self.assertEqual([(r["face"], r["bonus"]) for r in state["rolls"]], [(8, 5), (8, 0)])
        self.assertEqual(state["battle"]["enemy_effects"], [])
        self.act("CAST", crit)
        self.act("CAST", lucky, 409)
        self.assertEqual(self.act("ATTACK", self.bow.pk)["rolls"][0]["face"], 20)
        self.assertEqual(self.act("ATTACK", self.bow.pk)["rolls"][0]["face"], 8)

    def test_fear_forces_nonattack_and_fumble_waits_until_actual_d20(self):
        fear = self.add("fear")
        fumble = self.add("fumble", "spell_2")
        self.monster.attacks.create(effect="DEFENSE", value=2, speed=2)
        self.enter()
        self.act("CAST", fumble)
        self.act("CAST", fear)
        state = self.act("END_TURN")
        self.assertEqual((state["rolls"], state["battle"]["defense"]), ([], 2))
        self.assertEqual(state["battle"]["enemy_effects"], ["FUMBLE"])
        self.monster.attacks.filter(effect="DEFENSE").delete()
        state = self.act("END_TURN")
        self.assertEqual(state["rolls"][0]["face"], 1)
        self.assertEqual(state["battle"]["enemy_effects"], [])

    def test_fear_cancels_only_one_quick_action_and_cannot_be_stacked(self):
        self.attack.speed = 1
        self.attack.save()
        fear = self.add("fear")
        self.enter()
        self.assertEqual(self.act("CAST", fear)["battle"]["attack_index"], -1)
        self.assertEqual(self.api.get(self.url).json()["battle"]["attack_index"], -1)
        self.act("CAST", fear, 409)
        self.assertEqual(len(self.act("END_TURN")["rolls"]), 1)
        self.assertEqual(len(self.act("END_TURN")["rolls"]), 2)

    def test_stat_reductions_expire_without_mutating_the_template(self):
        weak = self.add("weakness")
        fog = self.add("silence", "spell_2")
        curse = self.add("curse", "spell_3")
        before = self.enter()["battle"]
        self.act("CAST", weak)
        self.assertEqual(self.act("END_TURN")["rolls"][0]["bonus"], 2)
        self.assertEqual(self.act("END_TURN")["rolls"][0]["bonus"], 4)
        self.act("CAST", fog)
        self.act("CAST", weak)
        now = self.act("CAST", curse)
        self.assertEqual(now["battle"]["flee_chance"], before["flee_chance"] + 15)
        self.assertEqual(self.act("END_TURN")["rolls"][0]["bonus"], 1)
        self.assertEqual(magic.adjusted("intellect", 2, ["SILENCE"]), 0)
        self.monster.refresh_from_db()
        self.assertEqual(self.monster.strength, 4)

    def test_poison_kill_awards_one_victory_at_end_of_enemy_turn(self):
        self.monster.health = 2
        self.monster.save()
        poison = self.add("venom")
        self.enter()
        self.assertEqual(self.act("CAST", poison)["battle"]["health"], 1)
        rev = self.revision
        win = self.act("END_TURN")
        self.assertEqual((win["event"], win["hero"]["coins"]), ("VICTORY", 5))
        self.act("END_TURN", expected=409, revision=rev)
        self.assertEqual(MonsterReward.objects.count(), 1)

    def test_enemy_cold_affects_next_attack_and_poison_can_defeat_and_respawn(self):
        self.attack.effect = "COLD_DAMAGE"
        self.attack.save()
        self.enter()
        cold = self.act("END_TURN")
        self.assertEqual(cold["hero"]["dexterity"], 0)
        self.attack.effect = "POISON"
        self.attack.save()
        poisoned = self.act("ATTACK", self.bow.pk)
        self.assertEqual(poisoned["rolls"][0]["bonus"], 0)
        self.assertEqual(poisoned["battle"]["hero_effects"], ["POISON"])
        Progress.objects.update(wounds=19, mana_spent=3)
        self.assertEqual(self.act("END_TURN")["event"], "DEATH")
        self.assertEqual(self.act("RESPAWN")["hero"]["mana"], 12)

    def test_thunder_costs_on_miss_or_resist_and_empty_staff_still_attacks(self):
        self.bow.snapshot = ITEMS["storm"]
        self.bow.save()
        self.enter()
        self.roll.return_value = 1
        self.assertEqual(self.act("ATTACK", self.bow.pk)["hero"]["mana"], 10)
        self.roll.return_value = 15
        with patch("expeditions.combat.randrange", return_value=25):
            hit = self.act("ATTACK", self.bow.pk)
        self.assertEqual((len(hit["rolls"]), hit["hero"]["mana"]), (2, 8))
        with patch("expeditions.combat.randrange", return_value=24):
            stun = self.act("ATTACK", self.bow.pk)
            self.assertEqual(len(stun["rolls"]), 1)
            Progress.objects.update(mana_spent=11)
            hit = self.act("ATTACK", self.bow.pk)
            self.assertEqual((hit["hero"]["mana"], hit["rolls"][0]["damage"], len(hit["rolls"])), (1, 4, 2))

    def test_armor_trigger_consumes_mana_only_on_damage(self):
        self.add("stormplate", "armor_1")
        self.enter()
        self.roll.return_value = 1
        self.assertEqual(self.act("END_TURN")["hero"]["mana"], 12)
        self.roll.return_value = 15
        with patch("expeditions.combat.randrange", return_value=0):
            state = self.act("END_TURN")
        self.assertEqual((state["hero"]["mana"], state["battle"]["enemy_effects"]), (10, ["THUNDER"]))
        self.assertEqual(state["battle"]["attack_index"], -1)
        self.assertFalse(self.act("END_TURN")["rolls"])

    def test_fire_weakens_defense_immediately_without_stacking(self):
        self.attack.effect = "FIRE"
        self.attack.speed = 1
        self.attack.save()
        self.enter()
        first = self.act("END_TURN")
        self.assertEqual([r["target"] for r in first["rolls"]], [10, 8])
        second = self.act("END_TURN")
        self.assertEqual([r["target"] for r in second["rolls"]], [8, 8])

    def test_unequipping_bonus_mana_before_drinking_does_not_refill_the_bonus(self):
        bottle = self.add(LARGE_MANA_POTION, "bag_1")
        self.assertEqual(self.api.post(self.url + "start/", {}, content_type="application/json").status_code, 200)
        Progress.objects.update(mana_spent=13)
        self.act("USE", bottle)
        self.add("hat", "armor_3")
        self.assertEqual(self.api.get(self.url).json()["hero"]["mana"], 5)

    def test_large_mana_potion_restores_only_missing_mana_and_costs_one(self):
        bottle = self.add(LARGE_MANA_POTION, "bag_1")
        spell = self.add("luck")
        self.enter()
        self.act("USE", bottle, 409)
        self.act("CAST", spell)
        restored = self.act("USE", bottle)
        self.assertEqual((restored["hero"]["mana"], restored["battle"]["remaining"]), (12, 1))
        self.assertFalse(InventoryItem.objects.filter(pk=bottle).exists())

    def test_mana_is_per_run_with_camp_tent_and_armor_bonus(self):
        self.add("hat", "armor_3")
        self.assertEqual(self.api.get("/api/game/stats/").json()["mana_limit"], 13)
        self.assertEqual(self.api.post(self.url+"start/", {}, content_type="application/json").status_code, 200)
        Progress.objects.update(mana_spent=7)
        self.assertEqual(self.api.get(self.url).json()["hero"]["mana"], 6)
        self.assertEqual(move(self.api, self.game, "UP", 0).json()["hero"]["mana"], 13)
        Progress.objects.update(mana_spent=3, tent_day=midnight(timezone.now()).date()-timedelta(days=1))
        self.assertEqual(self.api.get("/api/game/stats/").json()["mana"], 13)
