from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.test import TestCase, override_settings

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from inventory.models import InventoryItem
from inventory.services import get_items, move_item
from users.testing import bearer_client

from .models import StepBalance, StudyGroup
from .test_game import assign, move, path, student


class CombatTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.group = StudyGroup.objects.create(name="Лес")
        cls.game = assign(cls.group)
        cls.student = student("forest", cls.group, steps=20)
        cls.other = student("river", cls.group, steps=20)
        cls.enemy = MonsterTemplate.objects.create(name="Волк", health=5, coins=6, intelligence="STATIC")
        cls.enemy.attacks.create(effect="DAMAGE", value=3, speed=2)
        cls.prize = ItemTemplate.objects.create(name="Амулет", category="ACCESSORY")
        cls.mimic = MonsterTemplate.objects.create(
            name="Сундук", kind="MIMIC", health=1, drop_item=cls.prize, drop_chance=100, coins=3
        )
        maze = cls.game.maze
        maze.placements = maze.placements[:2] + [
            {"index": 3, "type": "CAMP"}, {"index": 4, "type": "MONSTER", "monster_id": cls.enemy.pk},
            {"index": 1, "type": "CHEST", "monster_id": cls.mimic.pk},
            {"index": 2, "type": "MERCHANT"},
        ]
        maze.save(update_fields=["placements"])

    def setUp(self):
        self.client = bearer_client(self.student)
        self.url = path(self.game)
        self.revision = 0

    def go(self, direction):
        response = move(self.client, self.game, direction, self.revision)
        self.assertEqual(response.status_code, 200, response.content)
        self.revision += 1
        self.assertEqual(response.json()["revision"], self.revision)
        return response.json()

    def act(self, action="ATTACK", item=0, status=200):
        data = {"action": action, "revision": self.revision}
        if item is not None:
            data["item_id"] = item
        response = self.client.post(self.url + "action/", data, content_type="application/json")
        self.assertEqual(response.status_code, status, response.content)
        if status == 200:
            self.revision += 1
            self.assertEqual(response.json()["revision"], self.revision)
        return response.json()

    def fight(self):
        self.go("UP")
        return self.go("RIGHT")

    def test_quick_full_and_potions_in_and_out_of_combat(self):
        state = self.fight()
        self.assertEqual(state["directions"], [])
        axe = next(w["id"] for w in state["hero"]["weapons"] if w["value"] == 3)
        p1, p2 = [p["id"] for p in state["hero"]["potions"]]
        self.act("USE", p1, 409)
        self.act("ATTACK", p1, 409)
        self.act("SELL", axe, 409)
        self.act("CLAIM", 1, 409)
        state = self.act()
        self.assertEqual((state["hero"]["health"], state["battle"]["remaining"]), (10, 1))
        self.assertEqual(self.client.get(self.url).json(), {**state, "event": None})
        state = self.act("ATTACK", axe)
        self.assertEqual((state["battle"]["health"], state["hero"]["health"]), (1, 7))
        used = self.act("USE", p1)
        self.assertEqual(used["hero"]["health"], 6)
        self.assertFalse(InventoryItem.objects.filter(pk=p1).exists())
        self.act("USE", p1, 409)
        end = self.act()
        self.assertEqual((end["event"], end["hero"]["coins"], end["steps"]), ("VICTORY", 6, 18))
        self.assertEqual(self.act("USE", p2)["hero"]["health"], 8)
        camp = self.go("LEFT")
        self.assertEqual((camp["event"], camp["hero"]["health"]), ("CAMP", 10))
        self.assertEqual(self.go("RIGHT")["cell"], "EMPTY")
        self.act(status=409)
        self.assertEqual(MonsterReward.objects.count(), 1)
        other = bearer_client(self.other)
        move(other, self.game, "UP", 0)
        state = move(other, self.game, "RIGHT", 1).json()
        self.assertEqual((state["battle"]["health"], state["hero"]["coins"]), (5, 0))

    def test_lethal_damage_returns_to_camp_and_resets_the_fight(self):
        self.enemy.attacks.update(value=10, speed=1)
        self.fight()
        state = self.act()
        self.assertEqual(state["event"], "DEATH")
        self.assertEqual((state["position"], state["checkpoint"], state["hero"]["health"]), (3, 3, 10))
        self.assertEqual((state["moves"], state["steps"]), (2, 18))
        self.assertIsNone(state["battle"])
        self.assertFalse(MonsterReward.objects.exists())
        self.assertEqual(self.go("RIGHT")["battle"]["health"], 5)

    def test_death_before_first_camp_returns_to_start_including_last_step(self):
        maze = self.game.maze
        maze.placements = [cell for cell in maze.placements if cell["type"] != "CAMP"]
        maze.save(update_fields=["placements"])
        self.enemy.attacks.update(value=10, speed=1)
        StepBalance.objects.filter(student=self.student).update(steps=2)
        self.fight()
        end = self.act()
        self.assertEqual((end["position"], end["cell"], end["steps"]), (0, "START", 0))
        self.assertIsNone(end["checkpoint"])
        self.assertEqual(end["visited"], [0, 3, 4])

    @patch("expeditions.tactics.choose", side_effect=[0, 1, 2, 3, 0])
    def test_equipment_attack_sequence_and_one_hit_shield(self, choose):
        items = get_items(self.student.pk)
        armor = next(i for i in items if i.slot == "bag_3")
        move_item(self.student.pk, armor.pk, "armor")
        self.enemy.attacks.update(speed=1)
        self.enemy.attacks.create(effect="DEFENSE", value=3, speed=1)
        self.enemy.attacks.create(effect="HEAL", value=1, speed=1)
        self.enemy.attacks.create(effect="POISON", value=2, speed=1)
        state = self.fight()
        self.assertEqual(state["hero"]["defense"], 2)
        axe = next(w["id"] for w in state["hero"]["weapons"] if w["value"] == 3)
        state = self.act("ATTACK", axe)
        self.assertEqual((state["hero"]["health"], state["battle"]["defense"]), (9, 3))
        state = self.act("ATTACK", axe)
        self.assertEqual((state["battle"]["health"], state["battle"]["defense"]), (2, 0))
        self.assertEqual((state["hero"]["health"], state["battle"]["attack_index"]), (7, 0))

    def test_chest_is_optional_and_rewards_can_be_spent_at_merchant(self):
        state = self.fight()
        axe = next(w for w in state["hero"]["weapons"] if w["value"] == 3)
        self.act("ATTACK", axe["id"])
        self.act("ATTACK", axe["id"])
        self.assertTrue(self.go("DOWN")["can_open"])
        self.assertEqual(self.go("RIGHT")["cell"], "MERCHANT")
        self.go("LEFT")
        self.act("OPEN", None)
        self.act("OPEN", None, 409)
        self.assertEqual(self.client.get(self.url).json()["encounter"]["kind"], "MIMIC")
        win = self.act()
        self.assertEqual((win["hero"]["coins"], win["hero"]["pending"]), (9, []))
        shop = self.go("RIGHT")["shop"]
        prize = next(row for row in shop["sell"] if row["name"] == self.prize.name)
        self.assertEqual(self.act("SELL", prize["id"])["hero"]["coins"], 11)
        self.assertEqual(self.act("BUY", self.prize.pk)["hero"]["coins"], 7)
        self.assertFalse(self.go("LEFT")["can_open"])
        self.assertEqual(self.go("UP")["cell"], "EMPTY")
        self.assertEqual(MonsterReward.objects.count(), 2)

    def test_images_are_scoped_to_the_current_cell(self):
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
            for _ in range(2):
                self.act("ATTACK", state["hero"]["weapons"][1]["id"])
            self.assertEqual(self.client.get(portrait).status_code, 404)
            self.go("DOWN")
            self.go("RIGHT")
            self.assertEqual(b"".join(self.client.get(offer).streaming_content), b"prize")
            self.assertEqual(bearer_client(self.other).get(offer).status_code, 404)
            self.prize.is_active = False
            self.prize.save()
            self.assertEqual(self.client.get(offer).status_code, 404)
