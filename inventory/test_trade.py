from concurrent.futures import ThreadPoolExecutor
from tempfile import TemporaryDirectory
from threading import Barrier
from uuid import uuid4

from django.core.files.base import ContentFile
from django.db import connections, transaction
from django.test import TestCase, override_settings, skipUnlessDBFeature

from catalog.models import ItemTemplate, MonsterTemplate
from catalog.rewards import award_victory
from core.management_api import StateConflict
from users.models import Role, User
from users.testing import RoleTransactionTestCase

from .models import Inventory, InventoryItem
from .services import get_items, move_item
from .starter import POTION
from .trade import merchant, receive_reward, trade, wallet


def student(name: str) -> User:
    return User.objects.create_user(username=name, role=Role.objects.get(code="STUDENT"))


class TradeTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.player = student("alice")
        cls.other = student("bob")

    def setUp(self) -> None:
        self.owner = self.player.pk

    def test_empty_catalog_sells_starter_potion_and_buys_only_own_instances(self) -> None:
        self.assertEqual(wallet(self.owner), {"coins": 0, "pending": []})
        shop = merchant(self.owner)
        self.assertEqual(len(shop["buy"]), 1)
        self.assertEqual(shop["buy"][0]["id"], 0)
        self.assertEqual(shop["buy"][0]["effects"], POTION["effects"])
        self.assertEqual(shop["buy"][0]["action_type"], "FULL")
        self.assertEqual(len(shop["sell"]), 3)
        dagger = next(row for row in shop["sell"] if row["slot"] == "pocket_2")
        self.assertEqual(dagger["price"], 2)
        with self.assertRaises(StateConflict):
            trade(self.owner, "BUY", 0)
        with self.assertRaises(StateConflict):
            trade(self.other.pk, "SELL", dagger["id"])
        trade(self.owner, "SELL", dagger["id"])
        with self.assertRaises(StateConflict):
            trade(self.owner, "SELL", dagger["id"])
        trade(self.owner, "SELL", shop["sell"][0]["id"])
        self.assertEqual(wallet(self.owner)["coins"], 4)
        trade(self.owner, "BUY", 0)
        self.assertEqual(wallet(self.owner)["coins"], 0)
        self.assertEqual(self.player.inventory.items.get(slot="bag_1").snapshot, POTION)
        self.assertEqual(wallet(self.other.pk)["coins"], 0)
        self.assertFalse(ItemTemplate.objects.exists())

    def test_catalog_filters_prices_and_sale_from_snapshot(self) -> None:
        get_items(self.owner)
        Inventory.objects.filter(pk=self.owner).update(coins=30)
        hidden = ItemTemplate.objects.create(name="Скрыт", category="CONSUMABLE", is_active=False)
        archived = ItemTemplate.objects.create(
            name="В архиве", category="CONSUMABLE", is_active=False, is_archived=True
        )
        item = ItemTemplate.objects.create(
            name="Эликсир", category="CONSUMABLE", description="Отвар трав", rarity="RARE"
        )
        item.effects.create(code="luck", value=1.5)
        self.assertEqual(merchant(self.owner)["buy"][1:], [{
            "id": item.pk, "name": "Эликсир", "category": "CONSUMABLE", "description": "Отвар трав",
            "price": 16, "rarity": "RARE", "effects": [{"code": "luck", "value": 1.5}],
            "size": "SMALL", "damage": None, "defense": None, "action_type": "QUICK", "slot": "",
            "illustration": None, "has_image": False,
        }])
        for unavailable in (hidden.pk, archived.pk, item.pk + 100):
            with self.assertRaises(StateConflict):
                trade(self.owner, "BUY", unavailable)
        trade(self.owner, "BUY", item.pk)
        item.delete()
        owned = self.player.inventory.items.get(slot="bag_1")
        self.assertEqual(owned.snapshot["effects"], [{"code": "luck", "value": 1.5}])
        self.assertEqual(wallet(self.owner)["coins"], 14)
        trade(self.owner, "SELL", owned.pk)
        self.assertEqual(wallet(self.owner)["coins"], 22)

    def test_full_bag_can_use_one_empty_pocket_but_never_stack_potions(self) -> None:
        dagger = get_items(self.owner)[2]
        move_item(self.owner, dagger.pk, "bag_1")
        Inventory.objects.filter(pk=self.owner).update(coins=20)
        trade(self.owner, "BUY", 0)
        self.assertEqual(self.player.inventory.items.get(slot="bag_2").snapshot, POTION)
        trade(self.owner, "BUY", 0)
        self.assertEqual(self.player.inventory.items.get(slot="pocket_2").snapshot, POTION)
        with self.assertRaises(StateConflict):
            trade(self.owner, "BUY", 0)
        self.assertEqual(wallet(self.owner)["coins"], 12)
        potion = self.player.inventory.items.filter(slot="pocket_1").first()
        trade(self.owner, "SELL", potion.pk)
        trade(self.owner, "BUY", 0)
        self.assertEqual(self.player.inventory.items.filter(slot="pocket_1").count(), 1)
        with self.assertRaises(StateConflict):
            trade(self.owner, "BUY", 0)
        self.assertEqual(wallet(self.owner)["coins"], 10)

    def test_legacy_accessories_are_hidden_and_not_tradable(self) -> None:
        get_items(self.owner)
        Inventory.objects.filter(pk=self.owner).update(coins=10)
        ring = ItemTemplate.objects.create(name="Кольцо", category="ACCESSORY")
        snapshot = {**POTION, "name": ring.name, "category": "ACCESSORY", "id": ring.pk}
        pending = self.player.inventory.pending.create(snapshot=snapshot)
        self.assertEqual(wallet(self.owner), {"coins": 10, "pending": []})
        self.assertEqual([offer["id"] for offer in merchant(self.owner)["buy"]], [0])
        for action, pk in (("BUY", ring.pk), ("CLAIM", pending.pk)):
            with self.assertRaises(StateConflict):
                trade(self.owner, action, pk)
        self.assertEqual(self.player.inventory.pending.get().snapshot, snapshot)
        self.assertEqual(wallet(self.owner)["coins"], 10)

    def test_reward_coin_only_and_immediate_item(self) -> None:
        wolf = MonsterTemplate.objects.create(name="Волк", health=5, coins=3)
        reward = award_victory(victory_id=uuid4(), player_id=self.owner, monster_id=wolf.pk)
        with self.assertRaises(StateConflict):
            receive_reward(self.other.pk, reward)
        receive_reward(self.owner, reward)
        self.assertEqual(wallet(self.owner), {"coins": 3, "pending": []})
        self.assertEqual(len(get_items(self.owner)), 3)
        item = ItemTemplate.objects.create(name="Эликсир", category="CONSUMABLE")
        mimic = MonsterTemplate.objects.create(
            kind="MIMIC", name="Мимик", health=5, coins=7, drop_item=item, drop_chance=100
        )
        receive_reward(
            self.owner, award_victory(victory_id=uuid4(), player_id=self.owner, monster_id=mimic.pk)
        )
        self.assertEqual(wallet(self.owner), {"coins": 10, "pending": []})
        self.assertEqual(self.player.inventory.items.get(slot="bag_1").snapshot["id"], item.pk)

    def test_claim_preserves_large_item_and_image_after_catalog_deletion(self) -> None:
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        item = ItemTemplate.objects.create(
            name="Молот", category="WEAPON", size="LARGE", damage=5,
            equipment_slot="hands", is_equippable=True,
        )
        dagger = get_items(self.owner)[2]
        move_item(self.owner, dagger.pk, "bag_1")
        item.image.save("hammer.png", ContentFile(b"hammer"))
        mimic = MonsterTemplate.objects.create(
            kind="MIMIC", name="Сундук", health=2, coins=1, drop_item=item, drop_chance=100
        )
        reward = award_victory(victory_id=uuid4(), player_id=self.owner, monster_id=mimic.pk)
        receive_reward(self.owner, reward)
        pending = self.player.inventory.pending.get()
        self.assertNotEqual(pending.image.name, item.image.name)
        mimic.delete()
        item.image.delete()
        item.delete()
        before = {"coins": 1, "pending": [{"id": pending.pk, "name": "Молот"}]}
        self.assertEqual(wallet(self.owner), before)
        self.assertEqual(wallet(self.other.pk)["pending"], [])
        for user in (self.other.pk, self.owner):
            with self.assertRaises(StateConflict):
                trade(user, "CLAIM", pending.pk)
        self.assertEqual(wallet(self.owner), before)
        trade(self.owner, "SELL", self.player.inventory.items.get(slot="bag_1").pk)
        with self.captureOnCommitCallbacks(execute=True):
            trade(self.owner, "CLAIM", pending.pk)
        self.assertEqual(wallet(self.owner), {"coins": 3, "pending": []})
        with self.assertRaises(StateConflict):
            trade(self.owner, "CLAIM", pending.pk)
        hammer = self.player.inventory.items.get(slot="bag_1")
        self.assertEqual(hammer.snapshot["damage"], 5)
        self.assertEqual(hammer.snapshot["hands_required"], 2)
        with hammer.image.open("rb") as image:
            self.assertEqual(image.read(), b"hammer")
        with self.captureOnCommitCallbacks(execute=True):
            trade(self.owner, "SELL", hammer.pk)
        self.assertFalse(hammer.image.storage.exists(hammer.image.name))

    def test_rollback_of_game_action_preserves_balance_and_items(self) -> None:
        original = merchant(self.owner)["sell"]
        with self.assertRaises(StateConflict), transaction.atomic():
            trade(self.owner, "SELL", original[0]["id"])
            trade(self.owner, "BUY", 0)
        self.assertEqual(wallet(self.owner)["coins"], 0)
        self.assertEqual(merchant(self.owner)["sell"], original)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentTradeTests(RoleTransactionTestCase):
    def test_parallel_purchases_spend_the_same_coins_only_once(self) -> None:
        user = student("alice")
        get_items(user.pk)
        InventoryItem.objects.filter(inventory_id=user.pk, slot="pocket_2").delete()
        Inventory.objects.filter(pk=user.pk).update(coins=4)
        ready = Barrier(2, timeout=10)

        def purchase() -> bool:
            try:
                ready.wait()
                trade(user.pk, "BUY", 0)
                return True
            except StateConflict:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            calls = [pool.submit(purchase) for _ in range(2)]
            self.assertCountEqual([call.result() for call in calls], [True, False])
        self.assertEqual(wallet(user.pk)["coins"], 0)
        self.assertEqual(len(get_items(user.pk)), 3)
