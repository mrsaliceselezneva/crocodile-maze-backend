from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

from django.db import connections, transaction
from django.test import TestCase, skipUnlessDBFeature

from catalog.models import ItemTemplate, MonsterTemplate
from catalog.rewards import award_victory
from core.management_api import StateConflict
from users.models import Role, User
from users.testing import RoleTransactionTestCase

from .models import Inventory, InventoryItem
from .services import get_items, move_item
from .starter import POTION
from .trade import loot_offer, merchant, receive_reward, trade, wallet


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
        self.assertEqual(wallet(self.owner), {"coins": 0})
        shop = merchant(self.owner)
        self.assertEqual(len(shop["buy"]), 1)
        self.assertEqual(shop["buy"][0]["id"], 0)
        self.assertEqual(shop["buy"][0]["effects"], POTION["effects"])
        self.assertEqual(shop["buy"][0]["action_type"], "QUICK")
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
        with self.assertRaises(StateConflict):
            trade(self.owner, "SELL", shop["sell"][0]["id"])
        trade(self.owner, "SELL", shop["sell"][1]["id"])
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
            name="Эликсир", category="CONSUMABLE", description="Отвар трав", rarity="RARE",
            action_type="FULL",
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
        self.assertEqual(owned.snapshot["action_type"], "QUICK")
        self.assertEqual(owned.snapshot["effects"], [{"code": "luck", "value": 1.5}])
        self.assertEqual(wallet(self.owner)["coins"], 14)
        trade(self.owner, "SELL", owned.pk)
        self.assertEqual(wallet(self.owner)["coins"], 22)

    def test_old_potion_snapshots_are_quick_in_shop_and_loot(self) -> None:
        get_items(self.owner)
        old = {**POTION, "action_type": "FULL"}
        potion = self.player.inventory.items.create(slot="bag_1", snapshot=old)
        pending = self.player.inventory.pending.create(snapshot=old)
        offer = next(row for row in merchant(self.owner)["sell"] if row["id"] == potion.pk)
        self.assertEqual(offer["action_type"], "QUICK")
        self.assertEqual(loot_offer(pending)["action_type"], "QUICK")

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
        self.assertEqual(wallet(self.owner), {"coins": 10})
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
        self.assertEqual(wallet(self.owner), {"coins": 3})
        self.assertEqual(len(get_items(self.owner)), 3)
        item = ItemTemplate.objects.create(name="Эликсир", category="CONSUMABLE")
        mimic = MonsterTemplate.objects.create(
            kind="MIMIC", name="Мимик", health=5, coins=7, drop_item=item, drop_chance=100
        )
        receive_reward(
            self.owner, award_victory(victory_id=uuid4(), player_id=self.owner, monster_id=mimic.pk)
        )
        self.assertEqual(wallet(self.owner), {"coins": 10})
        self.assertEqual(self.player.inventory.items.get(slot="bag_1").snapshot["id"], item.pk)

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
