from itertools import batched

from django.db import migrations


def quick_potions(apps, schema_editor):
    for model in ("InventoryItem", "PendingLoot"):
        records = apps.get_model("inventory", model).objects.using(schema_editor.connection.alias)
        potions = (
            records.select_for_update()
            .filter(snapshot__category="CONSUMABLE")
            .only("pk", "snapshot")
            .order_by("pk")
        )
        for batch in batched(potions.iterator(chunk_size=500), 500):
            changed = [entry for entry in batch if entry.snapshot.get("action_type") != "QUICK"]
            for entry in changed:
                entry.snapshot["action_type"] = "QUICK"
            records.bulk_update(changed, ["snapshot"])


class Migration(migrations.Migration):
    dependencies = [("inventory", "0004_immediate_loot")]

    operations = [
        # Откат не должен менять свойства изначально быстрых зелий.
        migrations.RunPython(quick_potions, migrations.RunPython.noop),
    ]
