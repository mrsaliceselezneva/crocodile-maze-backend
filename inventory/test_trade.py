from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.db import connections, transaction
from django.test import TestCase, skipUnlessDBFeature
from django.utils.timezone import now

from catalog.models import ItemTemplate, MonsterReward, MonsterTemplate
from catalog.rewards import award_victory
from core.management_api import StateConflict
from expeditions.models import Membership, Progress, StudentStats, StudyGroup
from expeditions.test_game import assign
from users.models import Role, User
from users.testing import RoleTransactionTestCase

from .models import Inventory, InventoryItem
from .services import get_items, move_item
from .starter import POTION, item
from .trade import loot_offer, merchant, receive_reward, resolve_loot, trade, wallet


def student(name: str) -> User:
    return User.objects.create_user(username=name, role=Role.objects.get(code="STUDENT"))


def visit(player: User) -> Progress:
    game = assign(StudyGroup.objects.create(name=player.username))
    return Progress.objects.create(student=player, assignment=game, position=2)


class TradeTests(TestCase):
    @classmethod
    def setUpTestData(cls) -> None:
        cls.player = student("alice")
        cls.other = student("bob")
        cls.progress = visit(cls.player)

    def setUp(self) -> None:
        self.owner = self.player.pk
        self.time = now()
        self.enterContext(patch("inventory.trade.choice", side_effect=lambda values: values[0]))

    def test_empty_catalog_offers_potions_and_tents_without_creating_templates(self) -> None:
        self.assertEqual(wallet(self.owner), {"coins": 0})
        shop = merchant(self.progress, self.time)
        self.assertEqual(set(shop), {"buy", "resets_at"})
        self.assertCountEqual([row["id"] for row in shop["buy"]], [0, -6, -5])
        self.assertEqual(shop["buy"][0]["id"], 0)
        self.assertEqual(shop["buy"][0]["effects"], POTION["effects"])
        self.assertEqual(shop["buy"][0]["action_type"], "QUICK")
        self.assertEqual(shop["buy"][0]["price"], 4)
        self.assertEqual(shop["buy"][0]["remaining"], 2)
        get_items(self.owner)
        with self.assertRaises(StateConflict):
            trade(self.progress, "BUY", 0, self.time)
        Inventory.objects.filter(pk=self.owner).update(coins=4)
        trade(self.progress, "BUY", 0, self.time)
        self.assertEqual(wallet(self.owner)["coins"], 0)
        self.assertEqual(self.player.inventory.items.get(slot="bag_1").snapshot, POTION)
        self.assertEqual(wallet(self.other.pk)["coins"], 0)
        self.assertFalse(ItemTemplate.objects.exists())

    def test_direct_sale_rejected_without_changing_or_issuing_inventory(self) -> None:
        items = get_items(self.owner)
        before = list(self.player.inventory.items.values())
        for progress in (self.progress, visit(self.other)):
            with self.assertRaises(StateConflict):
                trade(progress, "SELL", items[1].pk, self.time)
        self.assertFalse(Inventory.objects.filter(pk=self.other.pk).exists())
        self.assertEqual(list(self.player.inventory.items.values()), before)
        self.assertEqual(wallet(self.owner)["coins"], 0)

    def test_catalog_filters_prices_and_saved_snapshot(self) -> None:
        get_items(self.owner)
        Inventory.objects.filter(pk=self.owner).update(coins=30)
        hidden = ItemTemplate.objects.create(name="Скрыт", category="ARMOR", defense=2, is_active=False)
        archived = ItemTemplate.objects.create(
            name="В архиве", category="ARMOR", defense=2, is_active=False, is_archived=True,
        )
        potion = ItemTemplate.objects.create(name="Настой", category="CONSUMABLE")
        item = ItemTemplate.objects.create(
            name="Панцирь", category="ARMOR", armor_part="BODY", description="Чешуя", rarity="RARE",
            defense=2, action_type="FULL",
        )
        item.effects.create(code="luck", value=1.5)
        goods = merchant(self.progress, self.time)["buy"]
        self.assertEqual([offer["id"] for offer in goods], [0, item.pk, item.pk, item.pk, -6, -5])
        self.assertEqual(goods[1], {
            "offer_index": 1,
            "id": item.pk, "name": "Панцирь", "category": "ARMOR", "description": "Чешуя",
            "armor_part": "BODY", "magic_effect": "", "mana_cost": 0,
            "price": 15, "rarity": "RARE", "effects": [{"code": "luck", "value": 1.5}],
            "size": "SMALL", "damage": None, "defense": 2, "action_type": "FULL", "slot": "",
            "illustration": None, "has_image": False, "remaining": 1, "allowed_stats": [],
        })
        for unavailable in (hidden.pk, archived.pk, potion.pk, item.pk + 100):
            with self.assertRaises(StateConflict):
                trade(self.progress, "BUY", unavailable, self.time)
        trade(self.progress, "BUY", item.pk, self.time)
        item.delete()
        owned = self.player.inventory.items.get(slot="bag_1")
        self.assertEqual(owned.snapshot["action_type"], "FULL")
        self.assertEqual(owned.snapshot["armor_part"], "BODY")
        self.assertEqual(owned.snapshot["effects"], [{"code": "luck", "value": 1.5}])
        self.assertEqual(wallet(self.owner)["coins"], 15)

    def test_old_potion_snapshots_are_quick_in_loot(self) -> None:
        get_items(self.owner)
        old = {**POTION, "action_type": "FULL"}
        pending = self.player.inventory.pending.create(snapshot=old)
        self.assertEqual(loot_offer(pending)["action_type"], "QUICK")

    def test_weapon_stats_are_frozen_in_purchase_and_mimic_loot(self) -> None:
        get_items(self.owner)
        Inventory.objects.filter(pk=self.owner).update(coins=10)
        selected = ["intellect", "dexterity"]
        weapon = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", is_equippable=True, equipment_slot="hands",
            damage=1, allowed_stats=selected,
        )
        offers = merchant(self.progress, self.time)["buy"]
        self.assertEqual(next(row for row in offers if row["id"] == weapon.pk)["allowed_stats"], selected)
        trade(self.progress, "BUY", weapon.pk, self.time)
        mimic = MonsterTemplate.objects.create(
            name="Мимик", health=2, coins=4, kind="MIMIC", drop_item=weapon,
        )
        receive_reward(self.owner, award_victory(victory_id=uuid4(), player_id=self.owner, monster_id=mimic.pk))
        weapon.allowed_stats = ["strength"]
        weapon.save()
        for slot in ("bag_1", "bag_2"):
            self.assertEqual(self.player.inventory.items.get(slot=slot).snapshot["allowed_stats"], selected)
        old = {**self.player.inventory.items.get(slot="bag_1").snapshot, "illustration": "staff"}
        del old["allowed_stats"]
        pending = self.player.inventory.pending.create(snapshot=old)
        self.assertEqual(loot_offer(pending)["allowed_stats"], ["intellect"])

    def test_full_bag_can_use_one_empty_pocket_but_never_stack_potions(self) -> None:
        merchant(self.progress, self.time)
        dagger = get_items(self.owner)[2]
        move_item(self.owner, dagger.pk, "bag_1")
        Inventory.objects.filter(pk=self.owner).update(coins=20)
        self.player.inventory.items.create(slot="pocket_2", snapshot=POTION)
        self.player.inventory.items.create(slot="bag_3", snapshot=POTION)
        trade(self.progress, "BUY", 0, self.time)
        self.assertEqual(self.player.inventory.items.get(slot="bag_2").snapshot, POTION)
        with self.assertRaises(StateConflict):
            trade(self.progress, "BUY", 0, self.time)
        self.assertEqual(wallet(self.owner)["coins"], 16)
        self.player.inventory.items.filter(slot="pocket_2").delete()
        trade(self.progress, "BUY", 0, self.time)
        self.assertEqual(self.player.inventory.items.get(slot="pocket_2").snapshot, POTION)
        self.assertEqual(wallet(self.owner)["coins"], 12)
        self.player.inventory.items.filter(slot="pocket_1").delete()
        with self.assertRaises(StateConflict):
            trade(self.progress, "BUY", 0, self.time)
        self.assertEqual(wallet(self.owner)["coins"], 12)

    def test_bonus_slots_take_purchase_reward_and_pending_loot_in_order(self) -> None:
        get_items(self.owner)
        inventory = self.player.inventory
        Inventory.objects.filter(pk=self.owner).update(coins=10)
        for slot in ("bag_1", "bag_2", "bag_3"):
            inventory.items.create(slot=slot, snapshot=POTION)
        stats = StudentStats.objects.create(student=self.player, strength=10)
        merchant(self.progress, self.time)
        trade(self.progress, "BUY", 0, self.time)
        self.assertEqual(inventory.items.get(slot="bag_4").snapshot, POTION)
        with self.assertRaises(StateConflict):
            trade(self.progress, "BUY", 0, self.time)
        self.assertEqual(wallet(self.owner)["coins"], 6)

        Membership.objects.create(student=self.player, group=self.progress.assignment.group)
        sword = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=1, is_equippable=True, equipment_slot="hands",
        )
        stats.strength = 20
        stats.save(update_fields=["strength"])
        for _ in range(2):
            reward = MonsterReward.objects.create(
                player=self.player, victory_id=uuid4(), monster_id=1, monster_name="Феникс",
                coins=1, item_id=sword.pk, item_name=sword.name,
            )
            receive_reward(self.owner, reward, progress=self.progress)
        self.assertEqual(inventory.items.get(slot="bag_5").snapshot["id"], sword.pk)
        pending = inventory.pending.get()
        stats.strength = 30
        stats.save(update_fields=["strength"])
        resolve_loot(self.owner, pending, "TAKE", [])
        self.assertEqual(inventory.items.get(slot="bag_6").snapshot["id"], sword.pk)
        self.assertFalse(inventory.pending.exists())

    def test_legacy_accessories_are_hidden_and_not_tradable(self) -> None:
        get_items(self.owner)
        Inventory.objects.filter(pk=self.owner).update(coins=10)
        ring = ItemTemplate.objects.create(name="Кольцо", category="ACCESSORY")
        snapshot = {**POTION, "name": ring.name, "category": "ACCESSORY", "id": ring.pk}
        pending = self.player.inventory.pending.create(snapshot=snapshot)
        self.assertEqual(wallet(self.owner), {"coins": 10})
        self.assertCountEqual(
            [offer["id"] for offer in merchant(self.progress, self.time)["buy"]], [0, -6, -5],
        )
        for action, pk in (("BUY", ring.pk), ("CLAIM", pending.pk)):
            with self.assertRaises(StateConflict):
                trade(self.progress, action, pk, self.time)
        self.assertEqual(self.player.inventory.pending.get().snapshot, snapshot)
        self.assertEqual(wallet(self.owner)["coins"], 10)

    def test_purchase_can_shift_heavy_armor_without_replacing_equipment(self) -> None:
        get_items(self.owner)
        inventory = self.player.inventory
        inventory.coins = 30
        inventory.save(update_fields=["coins"])
        for slot in ("bag_1", "bag_2", "bag_3"):
            inventory.items.create(slot=slot, snapshot=POTION)
        armor = item("plate", "Доспех", "", "ARMOR", "FULL", size="LARGE", defense=2)
        plate = inventory.items.create(slot="armor_1", snapshot={**armor, "armor_part": "BODY"})
        boots = ItemTemplate.objects.create(name="Сапоги", category="ARMOR", armor_part="BOOTS", defense=1)
        merchant(self.progress, self.time)
        trade(self.progress, "BUY", boots.pk, self.time)
        plate.refresh_from_db()
        self.assertEqual(plate.slot, "armor_3")
        self.assertEqual(inventory.items.get(slot="armor_2").snapshot["id"], boots.pk)
        with self.assertRaises(StateConflict):
            trade(self.progress, "BUY", boots.pk, self.time)
        self.assertEqual(wallet(self.owner), {"coins": 26})

        Membership.objects.create(student=self.player, group=self.progress.assignment.group)
        helmet = ItemTemplate.objects.create(name="Шлем", category="ARMOR", armor_part="HELMET", defense=2)
        reward = MonsterReward.objects.create(
            victory_id=uuid4(), player=self.player, monster_id=1, monster_name="Феникс",
            coins=2, item_id=helmet.pk, item_name=helmet.name,
        )
        receive_reward(self.owner, reward, progress=self.progress)
        pending = inventory.pending.get()
        with self.assertRaises(StateConflict):
            resolve_loot(self.owner, pending, "TAKE", [])
        resolve_loot(self.owner, pending, "TAKE", [inventory.items.get(slot="armor_2").pk])
        plate.refresh_from_db()
        self.assertEqual(plate.slot, "armor_1")
        self.assertEqual(inventory.items.get(slot="armor_3").snapshot["id"], helmet.pk)
        self.assertEqual(wallet(self.owner), {"coins": 28})

    def test_reward_coin_only_and_immediate_item(self) -> None:
        wolf = MonsterTemplate.objects.create(name="Волк", health=5, coins=3)
        reward = award_victory(victory_id=uuid4(), player_id=self.owner, monster_id=wolf.pk)
        with self.assertRaises(StateConflict):
            receive_reward(self.other.pk, reward)
        receive_reward(self.owner, reward)
        self.assertEqual(wallet(self.owner), {"coins": 3})
        self.assertEqual(len(get_items(self.owner)), 3)
        item = ItemTemplate.objects.create(
            name="Меч", category="WEAPON", damage=1, is_equippable=True, equipment_slot="hands",
        )
        mimic = MonsterTemplate.objects.create(
            kind="MIMIC", name="Мимик", health=5, coins=7, drop_item=item
        )
        receive_reward(
            self.owner, award_victory(victory_id=uuid4(), player_id=self.owner, monster_id=mimic.pk)
        )
        self.assertEqual(wallet(self.owner), {"coins": 10})
        self.assertEqual(self.player.inventory.items.get(slot="bag_1").snapshot["id"], item.pk)

    def test_rollback_of_game_action_preserves_balance_and_items(self) -> None:
        get_items(self.owner)
        Inventory.objects.filter(pk=self.owner).update(coins=4)
        original = list(self.player.inventory.items.values())
        shop = merchant(self.progress, self.time)
        with self.assertRaises(StateConflict), transaction.atomic():
            trade(self.progress, "BUY", 0, self.time)
            trade(self.progress, "SELL", original[0]["id"], self.time)
        self.assertEqual(wallet(self.owner)["coins"], 4)
        self.assertEqual(list(self.player.inventory.items.values()), original)
        self.assertEqual(merchant(self.progress, self.time), shop)


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentTradeTests(RoleTransactionTestCase):
    def test_parallel_purchases_spend_the_same_coins_only_once(self) -> None:
        user = student("alice")
        progress, moment = visit(user), now()
        with patch("inventory.trade.choice", side_effect=lambda values: values[0]):
            merchant(progress, moment)
        get_items(user.pk)
        InventoryItem.objects.filter(inventory_id=user.pk, slot="pocket_2").delete()
        Inventory.objects.filter(pk=user.pk).update(coins=4)
        ready = Barrier(2, timeout=10)

        def purchase() -> bool:
            try:
                ready.wait()
                trade(progress, "BUY", 0, moment)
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
