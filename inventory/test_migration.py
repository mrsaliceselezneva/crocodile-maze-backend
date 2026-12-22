from django.db import IntegrityError, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor

from users.models import Role, User
from users.testing import RoleTransactionTestCase

from .models import InventoryItem
from .rules import footprint, playable_snapshot
from .services import get_items
from .starter import POTION, STARTER
from .trade import wallet


class StrengthBagMigrationTests(RoleTransactionTestCase):
    def test_bonus_bag_slots_validate_names_and_protect_large_items_on_rollback(self) -> None:
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        owner = User.objects.create_user(username="strong", role=Role.objects.get(code="STUDENT"))
        bow, *_ = get_items(owner.pk)
        for invalid in ("bag_0", "bag_01", "bag_xyz", "pocket_3"):
            with self.assertRaises(IntegrityError), transaction.atomic():
                InventoryItem.objects.filter(pk=bow.pk).update(slot=invalid)
        for slot in ("bag_4", "bag_3"):
            InventoryItem.objects.filter(pk=bow.pk).update(slot=slot)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(connection).migrate([("inventory", "0007_spellbook")])
        InventoryItem.objects.filter(pk=bow.pk).update(slot="bag_2")
        MigrationExecutor(connection).migrate([("inventory", "0007_spellbook")])
        self.assertEqual(InventoryItem.objects.get(pk=bow.pk).slot, "bag_2")


class ExpandedInventoryMigrationTests(RoleTransactionTestCase):
    def test_third_slots_preserve_legacy_armor_and_bag(self) -> None:
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        before = MigrationExecutor(connection).migrate([("inventory", "0005_quick_potions")]).apps
        owner = User.objects.create_user(username="legacy", role=Role.objects.get(code="STUDENT"))
        bag = before.get_model("inventory", "Inventory").objects.create(owner_id=owner.pk)
        armor = {**POTION, "category": "ARMOR", "size": "LARGE"}
        plate = bag.items.create(slot="armor_2", snapshot=armor)
        bow = bag.items.create(slot="bag_1", snapshot=STARTER[0][1])
        MigrationExecutor(connection).migrate([("inventory", "0006_expand_slots")])
        entries = InventoryItem.objects.filter(inventory_id=owner.pk)
        for old, pair in ((plate, ("armor_1", "armor_2")), (bow, ("bag_1", "bag_2"))):
            entry = entries.get(pk=old.pk)
            self.assertEqual((entry.slot, entry.snapshot), (old.slot, old.snapshot))
            self.assertEqual(footprint(entry, entry.slot), pair)
        owner.inventory.items.create(slot="armor_3", snapshot={**armor, "size": "SMALL", "armor_part": "HELMET"})
        owner.inventory.items.create(slot="bag_3", snapshot=POTION)
        self.assertEqual(entries.count(), 4)
        with self.assertRaises(IntegrityError), transaction.atomic():
            owner.inventory.items.create(slot="bag_4", snapshot=POTION)


class CompactInventoryMigrationTests(RoleTransactionTestCase):
    def test_existing_gear_overflow_images_and_untouched_starter(self) -> None:
        target = [("inventory", "0005_quick_potions")]
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))
        before = MigrationExecutor(connection).migrate([("inventory", "0002_wallet_pending_loot")]).apps
        inventories = before.get_model("inventory", "Inventory").objects
        role = Role.objects.get(code="STUDENT")

        def owner(name):
            user = User.objects.create_user(username=name, role=role)
            return inventories.create(owner_id=user.pk, coins=19)

        custom, demo, empty = owner("custom"), owner("demo"), owner("empty")
        old_potion = {**POTION, "action_type": "QUICK"}
        dagger = STARTER[2][1]
        ring = {**old_potion, "category": "ACCESSORY", "illustration": "ring", "name": "Кольцо"}
        armor = {**old_potion, "category": "ARMOR", "size": "LARGE", "illustration": "armor"}
        staff = {**STARTER[0][1], "illustration": "staff"}
        for slot, snapshot in (
            ("right_hand", {**dagger, "illustration": "sword"}),
            ("left_hand", {**dagger, "illustration": "axe"}),
            ("pocket_1", old_potion), ("pocket_1", old_potion), ("pocket_2", dagger),
            ("bag_1", staff), ("bag_3", armor), ("bag_5", ring),
        ):
            demo.items.create(slot=slot, snapshot=snapshot)
        custom.items.create(slot="bag_1", snapshot=staff)
        custom.items.create(slot="pocket_1", snapshot=old_potion)
        custom.items.create(slot="pocket_1", snapshot=old_potion)
        custom.items.create(slot="armor", snapshot=armor)
        custom.items.create(slot="accessory", snapshot=ring)
        custom.items.create(slot="bag_6", snapshot=dagger, image="inventory/blade.png")
        custom.pending.create(snapshot=old_potion)

        after = MigrationExecutor(connection).migrate(target).apps
        pending = after.get_model("inventory", "PendingLoot").objects
        kept = get_items(custom.pk)
        self.assertEqual([row.slot for row in kept], ["bag_1", "pocket_1", "pocket_2", "armor_1"])
        cells = [slot for row in kept for slot in footprint(row, row.slot)]
        self.assertEqual(len(cells), len(set(cells)))
        self.assertEqual(pending.filter(inventory_id=custom.pk).count(), 3)
        self.assertEqual(pending.get(image="inventory/blade.png").snapshot, dagger)
        self.assertEqual(wallet(custom.pk)["coins"], 19)
        self.assertNotIn("pending", wallet(custom.pk))
        self.assertCountEqual([(e.slot, playable_snapshot(e.snapshot)) for e in get_items(demo.pk)], STARTER)
        self.assertEqual(pending.filter(inventory_id=demo.pk).count(), 6)
        self.assertEqual(get_items(empty.pk), [])
        for invalid in ("armor", "accessory", "bag_3"):
            with self.assertRaises(IntegrityError), transaction.atomic():
                InventoryItem.objects.filter(pk=kept[0].pk).update(slot=invalid)


class QuickPotionMigrationTests(RoleTransactionTestCase):
    def test_normalizes_only_potions_and_preserves_every_instance_on_rollback(self):
        source = [("catalog", "0009_shield"), ("inventory", "0004_immediate_loot")]
        target = [("catalog", "0010_quick_potions"), ("inventory", "0005_quick_potions")]
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(latest))

        def migrate_to(targets):
            executor = MigrationExecutor(connection)
            executor.migrate(targets)
            return executor.loader.project_state(targets).apps

        before = migrate_to(source)
        role, _ = Role.objects.get_or_create(code="STUDENT")
        user = User.objects.create_user(username="alchemist", role=role)
        bag = before.get_model("inventory", "Inventory").objects.create(owner_id=user.pk, coins=19)
        template = before.get_model("catalog", "ItemTemplate").objects.create(
            name="Настой", category="CONSUMABLE", action_type="FULL",
        )
        snapshot = {**POTION, "id": template.pk, "name": template.name, "action_type": "FULL"}
        potion = bag.items.create(snapshot=snapshot, slot="bag_2", image="inventory/potion.png")
        pending = bag.pending.create(snapshot=snapshot, image="inventory/loot.png")
        bow = bag.items.create(snapshot=STARTER[0][1], slot="right_hand")
        expected = {**snapshot, "action_type": "QUICK"}

        for migrations in (target, source):
            apps = migrate_to(migrations)
            items = apps.get_model("inventory", "InventoryItem").objects
            loot = apps.get_model("inventory", "PendingLoot").objects
            kept = items.get(pk=potion.pk, inventory_id=bag.pk, slot="bag_2", image=potion.image.name)
            self.assertEqual(kept.snapshot, expected)
            self.assertEqual(loot.get(pk=pending.pk, image=pending.image.name).snapshot, expected)
            self.assertEqual(items.get(pk=bow.pk).snapshot, bow.snapshot)
            self.assertEqual(apps.get_model("inventory", "Inventory").objects.get(pk=bag.pk).coins, 19)
            saved = apps.get_model("catalog", "ItemTemplate").objects.get(pk=template.pk)
            self.assertEqual(saved.action_type, "QUICK")
