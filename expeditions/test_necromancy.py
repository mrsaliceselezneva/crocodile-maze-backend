from unittest.mock import patch

from django.test import TestCase

from catalog.models import MonsterReward, MonsterTemplate
from catalog.starter_catalog import ITEMS
from inventory.models import InventoryItem
from inventory.services import get_items, move_item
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
        self.assertEqual((hero["mana"], hero["health"], hero["skeleton_turns"]), (7, 11, 3))
        self.post(direction="RIGHT")
        self.post("CAST", item_id=spell, status=409)
        self.post("RAISE", item_id=spell, status=409)
        self.roll.return_value = 1
        for hits in range(1, 5):
            step = self.post("END_TURN")
            turns = min(3, hits)
            self.assertEqual(step["hero"]["skeleton_turns"], 3 - turns)
            self.assertEqual((step["battle"]["health"], step["hero"]["health"]), (9 - 2 * turns, 11 - turns))
        self.assertEqual(self.state()["hero"]["skeleton_turns"], 0)

    def test_skeleton_dissolves_before_taking_last_hp_and_on_death(self):
        self.enter()
        self.roll.return_value = 1
        progress = Progress.objects.filter(student=self.user)
        progress.update(wounds=11, skeleton_turns=3)
        step = self.post("END_TURN")
        self.assertEqual((step["hero"]["health"], step["hero"]["skeleton_turns"], step["battle"]["health"]), (1, 0, 9))
        self.roll.return_value = 20
        progress.update(wounds=9, skeleton_turns=3)
        death = self.post("END_TURN")
        self.assertEqual((death["event"], death["hero"]["skeleton_turns"]), ("DEATH", 0))

    def test_squad_skeleton_belongs_to_caster_and_can_finish_an_enemy(self):
        dagger = InventoryItem.objects.get(inventory_id=self.user.pk, slot="pocket_2")
        move_item(self.user.pk, dagger.pk, "right_hand")
        other = student("guard", self.group, steps=20)
        client = bearer_client(other)
        start(client, self.game)
        self.post("INVITE", student_id=other.pk)
        self.post("ACCEPT", client=client)
        self.post(direction="RIGHT")
        self.post("CONFIRM", client=client)
        self.post("RAISE", item_id=self.spells["raise"])
        self.assertEqual(self.state(client)["hero"]["skeleton_turns"], 0)
        self.monster.health = 5
        self.monster.save()
        self.post(direction="RIGHT")
        self.post("CONFIRM", client=client)
        ally = self.state(client)["hero"]
        self.post("CAST", item_id=self.spells["drain"], client=client, status=409)
        self.post("CAST", item_id=self.spells["drain"])
        guarded = self.post("CAST", item_id=self.spells["bone"])
        self.assertEqual((guarded["hero"]["health"], guarded["hero"]["mana"]), (11, 4))
        self.assertEqual((guarded["battle"]["remaining"], guarded["battle"]["hero_effects"]), (2, ["BONE"]))
        peer = self.state(client)
        self.assertEqual((peer["battle"]["health"], peer["battle"]["hero_effects"]), (3, []))
        self.assertEqual(peer["hero"], ally)
        waiting = self.post("DODGE")
        self.assertEqual(waiting["hero"]["skeleton_turns"], 3)
        victory = self.post("ATTACK", item_id=dagger.pk)
        self.assertEqual((victory["event"], victory["hero"]["skeleton_turns"]), ("VICTORY", 2))
        self.assertEqual([roll["side"] for roll in victory["rolls"]], ["HERO"])
        self.assertEqual(MonsterReward.objects.count(), 1)
        self.assertIsNone(self.state(client)["battle"])
