from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor

from users.models import Role, User
from users.testing import RoleTransactionTestCase

from .models import InventoryItem
from .rules import footprint
from .services import get_items
from .starter import POTION, STARTER
from .trade import wallet


class CompactInventoryMigrationTests(RoleTransactionTestCase):
    def test_existing_gear_overflow_images_and_untouched_starter(self) -> None:
        target = [("inventory", "0003_compact_inventory")]
        before = MigrationExecutor(connection).migrate([("inventory", "0002_wallet_pending_loot")]).apps
        self.addCleanup(lambda: MigrationExecutor(connection).migrate(target))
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
        self.assertEqual([row["name"] for row in wallet(custom.pk)["pending"]], ["Зелье здоровья", "Кинжал"])
        self.assertCountEqual([(e.slot, e.snapshot) for e in get_items(demo.pk)], STARTER)
        self.assertEqual(pending.filter(inventory_id=demo.pk).count(), 6)
        self.assertEqual(get_items(empty.pk), [])
        for invalid in ("armor", "accessory", "bag_3"):
            with self.assertRaises(IntegrityError), transaction.atomic():
                InventoryItem.objects.filter(pk=kept[0].pk).update(slot=invalid)
