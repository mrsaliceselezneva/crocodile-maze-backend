from unittest.mock import patch

from django.test import TestCase

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from catalog.starter_catalog import ITEMS
from inventory.models import CompanionItem, InventoryItem
from inventory.services import get_items
from inventory.starter import BOW, MANA_POTION
from users.testing import bearer_client

from .models import Progress, StudentStats, StudyGroup
from .test_game import assign, path, start, student
from .test_patrol import board, instance


class NecromancyTests(TestCase):
    def setUp(self):
        self.group = StudyGroup.objects.create(name="Склеп", allow_squads=True)
        self.user = student("wizard", self.group, steps=20)
        self.api = bearer_client(self.user)
        self.monster = MonsterTemplate.objects.create(name="Некромант", health=9, coins=4, intelligence="STATIC")
        self.attack = self.monster.attacks.create(effect="DRAIN", value=2, speed=2)
        self.game = assign(self.group, board(3, [instance(2, self.monster)]))
        self.game.fallen_cells = [1]
        self.game.save(update_fields=["fallen_cells"])
        self.url = path(self.game)
        get_items(self.user.pk)
        StudentStats.objects.create(student=self.user, max_mana=8, max_health=12)
        self.roll = self.enterContext(patch("expeditions.dice.randint", return_value=15))
        self.spells = {
            key: InventoryItem.objects.create(
                inventory_id=self.user.pk, slot=f"spell_{i}", snapshot={**ITEMS[key], "id": None, "illustration": None}
            ).pk for i, key in enumerate(("drain", "bone", "raise"), 1)
        }
        self.assertEqual(start(self.api, self.game).status_code, 200)

    def state(self, client=None):
        return (client or self.api).get(self.url).json()

    def post(self, action=None, *, status=200, client=None, **data):
        client = client or self.api
        if action:
            data["action"] = action
        route = "move" if not action else "squad" if action in ("INVITE", "ACCEPT", "CONFIRM") else "action"
        data.setdefault("revision", self.state(client)["revision"])
        response = client.post(self.url + route + "/", data, content_type="application/json")
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def enter(self):
        self.post(direction="RIGHT")
        return self.post(direction="RIGHT")

    def test_drain_pays_hp_even_on_miss_and_heals_only_actual_damage(self):
        self.monster.health = 1
        self.monster.save()
        self.enter()
        Progress.objects.filter(student=self.user).update(wounds=4)
        self.roll.side_effect = [1, 20]
        miss = self.post("CAST", item_id=self.spells["drain"])
        self.assertEqual((miss["hero"]["health"], miss["hero"]["mana"], miss["battle"]["remaining"]), (7, 6, 2))
        kill = self.post("CAST", item_id=self.spells["drain"])
        self.assertEqual((kill["event"], kill["hero"]["health"], kill["hero"]["mana"]), ("VICTORY", 7, 4))

    def test_drain_cannot_sacrifice_last_hp_or_pay_without_mana(self):
        self.enter()
        for wounds, mana_spent in ((11, 0), (0, 7)):
            Progress.objects.filter(student=self.user).update(wounds=wounds, mana_spent=mana_spent)
            before = self.state()
            self.post("CAST", item_id=self.spells["drain"], status=409)
            self.assertEqual(self.state(), before)

    def test_bone_blocks_one_hit_and_monster_steals_only_unblocked_life(self):
        self.attack.speed = 1
        self.attack.save()
        self.enter()
        self.post("CAST", item_id=self.spells["drain"])
        guarded = self.post("CAST", item_id=self.spells["bone"])
        self.assertEqual((guarded["battle"]["health"], guarded["hero"]["health"]), (7, 11))
        self.assertEqual(guarded["battle"]["hero_effects"], ["BONE"])
        self.post("CAST", item_id=self.spells["bone"], status=409)
        blocked = self.post("END_TURN")
        self.assertEqual([r["damage"] for r in blocked["rolls"]], [0, 2])
        self.assertEqual([r.get("absorbed") for r in blocked["rolls"]], [2, None])
        self.assertEqual((blocked["battle"]["health"], blocked["hero"]["health"]), (9, 9))
        self.assertEqual(blocked["battle"]["hero_effects"], [])

    @patch("expeditions.combat.randrange", return_value=0)
    def test_defense_dodge_and_bone_limit_drain_to_remaining_damage(self, chance):
        self.attack.value = 5
        self.attack.save()
        self.enter()
        self.post("CAST", item_id=self.spells["drain"])
        self.post("CAST", item_id=self.spells["bone"])
        self.post("DEFEND")
        result = self.post("DODGE")
        roll, = result["rolls"]
        self.assertTrue(roll["dodged"])
        self.assertEqual((roll["target"], roll["reduced"], roll["absorbed"], roll["damage"]), (13, 2, 2, 1))
        self.assertEqual((result["battle"]["health"], result["hero"]["health"]), (8, 10))
        self.assertEqual(result["battle"]["hero_effects"], [])

    def test_skeleton_requires_book_and_remains_and_cannot_be_duplicated(self):
        spell = self.spells["raise"]
        self.post("RAISE", item_id=spell, status=409)
        bones = self.post(direction="RIGHT")
        self.post("RAISE", item_id=self.spells["bone"], status=409)
        self.post("RAISE", item_id=spell)
        self.post("RAISE", item_id=spell, revision=bones["revision"], status=409)
        self.post("RAISE", item_id=spell, status=409)
        summoned = self.state()
        self.assertTrue(summoned["fallen"])
        self.assertEqual(summoned["steps"], bones["steps"])
        hero = summoned["hero"]
        self.assertEqual((hero["mana"], hero["health"], hero["skeleton_turns"]), (3, 11, 0))
        self.assertEqual(hero["companion"], {
            "kind": "SKELETON", "attack": 1, "defense": 1, "remaining": 0, "daily_cost": 1,
        })
        self.post("COMPANION_ATTACK", status=409)
        self.post(direction="RIGHT")
        self.post("CAST", item_id=spell, status=409)
        self.post("RAISE", item_id=spell, status=409)
        self.roll.return_value = 1
        for _ in range(4):
            step = self.post("END_TURN")
            self.assertEqual(step["hero"]["companion"]["remaining"], 2)
            self.assertEqual((step["battle"]["health"], step["hero"]["health"]), (9, 10))

    def raise_skeleton(self):
        self.post(direction="RIGHT")
        return self.post("RAISE", item_id=self.spells["raise"])

    def test_skeleton_charges_for_entry_miss_and_guard_but_spends_no_hero_actions(self):
        self.raise_skeleton()
        entered = self.post(direction="RIGHT")
        self.assertEqual(entered["hero"]["health"], 10)
        self.assertEqual(self.state()["hero"]["health"], 10)
        self.post("COMPANION_ATTACK", item_id=self.spells["raise"], status=400)
        self.roll.return_value = 1
        miss = self.post("COMPANION_ATTACK")
        self.assertEqual((miss["hero"]["health"], miss["battle"]["health"]), (9, 9))
        self.assertEqual(miss["rolls"][0]["side"], "COMPANION")
        self.post("COMPANION_ATTACK", revision=entered["revision"], status=409)
        self.assertEqual(self.state()["hero"]["companion"]["remaining"], 1)
        guarded = self.post("COMPANION_GUARD")
        self.assertEqual((guarded["hero"]["health"], guarded["hero"]["defense"]), (8, 1))
        self.assertEqual((guarded["battle"]["remaining"], guarded["battle"]["round"]), (2, 1))
        self.post("COMPANION_ATTACK", status=409)
        after = self.post("END_TURN")
        self.assertEqual((after["rolls"][0]["target"], after["hero"]["defense"]), (11, 0))
        self.assertEqual((after["hero"]["companion"]["remaining"], after["hero"]["health"]), (2, 8))
        with patch("expeditions.combat.randrange", return_value=0):
            self.assertIsNone(self.post("FLEE")["battle"])
        self.assertEqual(self.post(direction="RIGHT")["hero"]["health"], 7)

    def test_skeleton_preserves_last_hp_and_is_lost_on_defeat(self):
        self.raise_skeleton()
        Progress.objects.filter(student=self.user).update(wounds=9)
        self.post(direction="RIGHT")
        self.assertEqual(self.post("COMPANION_GUARD")["hero"]["health"], 1)
        self.post("COMPANION_ATTACK", status=409)
        self.post("COMPANION_GUARD", status=409)
        death = self.post("END_TURN")
        self.assertEqual((death["event"], death["hero"]["companion"]), ("DEATH", None))
        self.assertIsNone(self.post("RESPAWN")["hero"]["companion"])

    def test_unpaid_skeleton_skips_the_whole_battle_even_after_healing(self):
        self.raise_skeleton()
        Progress.objects.filter(student=self.user).update(wounds=11)
        entered = self.post(direction="RIGHT")
        self.assertEqual((entered["hero"]["health"], entered["hero"]["companion"]["remaining"]), (1, 0))
        potion = entered["hero"]["potions"][0]["id"]
        healed = self.post("USE", item_id=potion)
        self.assertEqual(healed["hero"]["health"], 3)
        self.roll.return_value = 1
        self.post("END_TURN")
        self.post("COMPANION_ATTACK", status=409)
        self.assertEqual(self.state()["hero"]["companion"]["remaining"], 0)

    def test_skeleton_sword_and_shield_ignore_backpack_and_hero_charms(self):
        self.raise_skeleton()
        for slot, key in (("right_hand", "sabre"), ("left_hand", "oak"), ("bag_1", "hammer")):
            CompanionItem.objects.create(inventory_id=self.user.pk, slot=slot, snapshot=ITEMS[key])
        entered = self.post(direction="RIGHT")
        companion = entered["hero"]["companion"]
        self.assertEqual((companion["attack"], companion["defense"]), (2, 3))
        progress = Progress.objects.get(student=self.user)
        progress.battle["hero_effects"] = ["ECHO", "CRIT"]
        progress.save(update_fields=["battle"])
        self.assertEqual(self.post("COMPANION_GUARD")["hero"]["defense"], 3)
        strike = self.post("COMPANION_ATTACK")
        self.assertEqual(strike["battle"]["hero_effects"], ["ECHO", "CRIT"])
        self.assertEqual(strike["battle"]["health"], 7)
        self.assertEqual([roll["face"] for roll in strike["rolls"]], [15])

    def test_skeleton_bow_uses_dexterity_can_finish_enemy_once(self):
        self.raise_skeleton()
        CompanionItem.objects.create(inventory_id=self.user.pk, slot="right_hand", snapshot=BOW)
        self.monster.health = 4
        self.monster.save()
        self.post(direction="RIGHT")
        strike = self.post("COMPANION_ATTACK")
        self.assertEqual(strike["rolls"][0]["stat"], "dexterity")
        victory = self.post("COMPANION_ATTACK")
        self.assertEqual((victory["event"], victory["hero"]["coins"]), ("VICTORY", 4))
        self.assertTrue(Progress.objects.get(student=self.user).after_victory)
        self.assertEqual((victory["hero"]["health"], victory["hero"]["companion"]["remaining"]), (8, 0))
        self.post("COMPANION_ATTACK", status=409)
        self.assertEqual(MonsterReward.objects.count(), 1)

    def summon_druid(self, key):
        spell = InventoryItem.objects.create(
            inventory_id=self.user.pk, slot="spell_4", snapshot={**ITEMS[key], "id": None, "illustration": None},
        )
        summon = self.post("SUMMON", item_id=spell.pk)
        self.assertEqual((summon["hero"]["mana"], summon["hero"]["health"]), (3, 12))
        self.enter()
        self.post("CAST", item_id=spell.pk, status=409)
        self.post("DISMISS", status=409)

    def test_ent_guards_and_attacks_without_taking_hero_actions(self):
        self.summon_druid("call_ent")
        guarded = self.post("COMPANION_GUARD")
        self.assertEqual(guarded["hero"]["defense"], 2)
        hit = self.post("COMPANION_ATTACK")
        self.assertEqual((hit["battle"]["remaining"], hit["battle"]["health"]), (2, 8))
        self.assertEqual((hit["hero"]["mana"], hit["hero"]["health"]), (3, 12))
        self.post("COMPANION_GUARD", status=409)
        self.assertEqual(self.post("END_TURN")["hero"]["companion"]["remaining"], 2)

    def test_golem_only_pays_mana_for_guard_and_can_still_attack_at_zero_mana(self):
        Progress.objects.filter(student=self.user).update(companion="GOLEM", mana_spent=7)
        self.enter()
        guarded = self.post("COMPANION_GUARD")["hero"]
        self.assertEqual((guarded["mana"], guarded["defense"], guarded["companion"]["daily_cost"]), (0, 2, 0))
        self.post("COMPANION_GUARD", status=409)
        strike = self.post("COMPANION_ATTACK")
        self.assertEqual((strike["rolls"][0]["bonus"], strike["battle"]["health"]), (0, 7))
        self.assertEqual((strike["hero"]["companion"]["remaining"], strike["battle"]["remaining"]), (0, 2))

    def test_forged_uses_own_stats_and_charges_once_per_encounter(self):
        self.assertIsNone(self.state()["hero"]["forge"])
        scroll, sword, shield = [
            InventoryItem.objects.create(
                inventory_id=self.user.pk, slot=slot, snapshot={**ITEMS[key], "id": None, "illustration": None},
            ) for slot, key in (("spell_4", "call_forged"), ("bag_1", "sabre"), ("bag_2", "oak"))
        ]
        hero = self.state()["hero"]
        self.assertEqual(hero["spells"][-1]["mana_cost"], 0)
        self.assertEqual(hero["forge"]["swords"][0]["id"], sword.pk)
        self.assertEqual(hero["forge"]["shields"][0]["id"], shield.pk)
        Progress.objects.filter(student=self.user).update(
            companion="FORGED", forged_attack=4, forged_defense=3, mana_spent=7,
        )
        hero = self.enter()["hero"]
        self.assertEqual((hero["mana"], hero["companion"]["daily_cost"]), (0, 1))
        self.post("CAST", item_id=scroll.pk, status=409)
        self.assertEqual(self.post("COMPANION_GUARD")["hero"]["defense"], 3)
        self.assertEqual(self.post("COMPANION_ATTACK")["battle"]["health"], 5)
        self.assertEqual(self.post("END_TURN")["hero"]["companion"]["remaining"], 2)
        self.assertEqual(Progress.objects.get(student=self.user).mana_spent, 8)

    def test_unpaid_forged_cannot_join_after_a_mana_potion(self):
        Progress.objects.filter(student=self.user).update(
            companion="FORGED", forged_attack=3, forged_defense=2, mana_spent=8,
        )
        potion = InventoryItem.objects.create(inventory_id=self.user.pk, slot="bag_1", snapshot=MANA_POTION)
        self.assertEqual(self.enter()["hero"]["companion"]["remaining"], 0)
        self.assertGreater(self.post("USE", item_id=potion.pk)["hero"]["mana"], 0)
        self.post("END_TURN")
        self.post("COMPANION_ATTACK", status=409)
        self.post("COMPANION_GUARD", status=409)

    @patch("expeditions.companion_combat.randrange", side_effect=[30, 29])
    def test_banshee_scream_frightens_even_a_stronger_monster(self, chance):
        self.monster.health = 20
        self.monster.save()
        Progress.objects.filter(student=self.user).update(companion="BANSHEE")
        self.assertEqual(self.enter()["hero"]["health"], 11)
        self.post("COMPANION_GUARD", status=409)
        first = self.post("COMPANION_ATTACK")
        self.assertEqual((first["rolls"][0]["bonus"], first["battle"]["enemy_effects"]), (2, []))
        second = self.post("COMPANION_ATTACK")
        self.assertEqual((second["battle"]["health"], second["battle"]["enemy_effects"]), (18, ["FEAR"]))
        self.assertEqual((second["hero"]["health"], chance.call_count), (11, 2))
        self.post("END_TURN")
        self.upgrade_boss()
        self.assertEqual(self.post("COMPANION_ATTACK")["battle"]["enemy_effects"], [])
        self.assertEqual(chance.call_count, 2)

    @patch("expeditions.companion_combat.randrange", return_value=29)
    def test_banshee_rescues_after_spending_both_actions_but_cannot_enter_again_at_one_hp(self, chance):
        self.attack.value = 20
        self.attack.speed = 1
        self.attack.save()
        Progress.objects.filter(student=self.user).update(companion="BANSHEE", banshee_saves=1)
        self.enter()
        self.roll.return_value = 1
        self.post("COMPANION_ATTACK")
        self.post("COMPANION_ATTACK")
        self.roll.return_value = 15
        escaped = self.post("END_TURN")
        self.assertEqual((escaped["event"], escaped["position"], escaped["battle"]), ("FLEE", 1, None))
        self.assertEqual((escaped["hero"]["health"], escaped["hero"]["companion"]["daily_cost"]), (1, 3))
        self.assertEqual((len(escaped["rolls"]), escaped["movement_locked_until"]), (1, None))
        self.assertFalse(MonsterReward.objects.exists())
        self.game.refresh_from_db()
        self.assertNotIn(2, self.game.fallen_cells)
        self.assertEqual(self.post(direction="RIGHT")["hero"]["companion"]["remaining"], 0)
        self.assertEqual(self.post("END_TURN")["event"], "DEATH")
        chance.assert_called_once_with(100)

    @patch("expeditions.companion_combat.randrange", return_value=30)
    def test_banshee_can_fail_to_save(self, chance):
        Progress.objects.filter(student=self.user).update(companion="BANSHEE", wounds=9)
        self.enter()
        self.assertEqual(self.post("END_TURN")["event"], "DEATH")
        chance.assert_called_once_with(100)

    @patch("expeditions.combat.randrange", return_value=99)
    @patch("expeditions.companion_combat.randrange", return_value=0)
    def test_banshee_can_still_save_after_a_failed_escape(self, save, escape):
        Progress.objects.filter(student=self.user).update(companion="BANSHEE", wounds=9)
        self.enter()
        escaped = self.post("FLEE")
        self.assertEqual((escaped["event"], escaped["position"], escaped["battle"]), ("FLEE", 1, None))
        self.assertEqual(escaped["hero"]["companion"]["daily_cost"], 2)
        save.assert_called_once_with(100)
        escape.assert_called_once_with(100)

    @patch("expeditions.companion_combat.randrange", return_value=0)
    def test_banshee_never_saves_from_end_of_turn_poison(self, chance):
        Progress.objects.filter(student=self.user).update(companion="BANSHEE", wounds=10)
        self.enter()
        run = Progress.objects.get(student=self.user)
        run.battle["hero_effects"] = ["POISON"]
        run.save(update_fields=["battle"])
        self.assertEqual(self.post("END_TURN")["event"], "DEATH")
        chance.assert_not_called()

    @patch("expeditions.companion_combat.randrange", side_effect=[25, 24])
    def test_wolf_only_attacks_and_can_frighten_weaker_monster(self, chance):
        self.summon_druid("call_wolf")
        self.post("COMPANION_GUARD", status=409)
        first = self.post("COMPANION_ATTACK")
        self.assertEqual(first["battle"]["enemy_effects"], [])
        second = self.post("COMPANION_ATTACK")
        self.assertEqual(second["battle"]["enemy_effects"], ["FEAR"])
        self.assertEqual((second["hero"]["mana"], second["hero"]["health"]), (3, 12))
        self.assertEqual(chance.call_count, 2)
        self.assertEqual(self.post("END_TURN")["rolls"], [])

    @patch("expeditions.companion_combat.randrange", return_value=0)
    def test_wolf_uses_maximum_health_and_never_frightens_a_boss(self, chance):
        self.monster.health = 12
        self.monster.save()
        self.summon_druid("call_wolf")
        first = self.post("COMPANION_ATTACK")
        self.assertEqual((first["battle"]["health"], first["battle"]["enemy_effects"]), (11, []))
        self.upgrade_boss()
        second = self.post("COMPANION_ATTACK")
        self.assertEqual(second["battle"]["enemy_effects"], [])
        chance.assert_not_called()

    def upgrade_boss(self):
        self.monster.health = 9
        self.monster.intelligence = "BOSS"
        self.monster.radius = 2
        self.monster.intellect = 10
        self.monster.points = 1
        self.monster.drop_item = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", is_equippable=True, equipment_slot="hands", damage=2,
        )
        self.monster.save()

    def test_squad_skeleton_belongs_to_caster_and_can_finish_an_enemy(self):
        other = student("guard", self.group, steps=20)
        client = bearer_client(other)
        start(client, self.game)
        self.post("INVITE", student_id=other.pk)
        self.post("ACCEPT", client=client)
        self.post(direction="RIGHT")
        self.post("CONFIRM", client=client)
        self.post("RAISE", item_id=self.spells["raise"])
        self.assertIsNone(self.state(client)["hero"]["companion"])
        self.monster.health = 2
        self.monster.save()
        self.post(direction="RIGHT")
        self.post("CONFIRM", client=client)
        ally = self.state(client)["hero"]
        self.post("COMPANION_ATTACK", client=client, status=409)
        guarded = self.post("CAST", item_id=self.spells["bone"])
        self.assertEqual((guarded["hero"]["health"], guarded["hero"]["mana"]), (9, 2))
        self.assertEqual((guarded["battle"]["remaining"], guarded["battle"]["hero_effects"]), (2, ["BONE"]))
        self.post("COMPANION_ATTACK")
        peer = self.state(client)
        self.assertEqual((peer["battle"]["health"], peer["battle"]["hero_effects"]), (1, []))
        self.assertEqual(peer["hero"], ally)
        waiting = self.post("DODGE")
        self.assertEqual(waiting["hero"]["companion"]["remaining"], 1)
        victory = self.post("COMPANION_ATTACK")
        self.assertEqual((victory["event"], victory["hero"]["health"]), ("VICTORY", 7))
        self.assertEqual([roll["side"] for roll in victory["rolls"]], ["COMPANION"])
        self.assertEqual(MonsterReward.objects.count(), 1)
        self.assertIsNone(self.state(client)["battle"])
