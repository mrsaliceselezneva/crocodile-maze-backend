from django.db import migrations, models


SLOTS = (
    "right_hand", "left_hand", "pocket_1", "pocket_2",
    "bag_1", "bag_2", "bag_3", "armor_1", "armor_2", "armor_3",
)


class Migration(migrations.Migration):
    dependencies = [("inventory", "0005_quick_potions")]

    operations = [
        migrations.RemoveConstraint(model_name="inventoryitem", name="inventory_valid_slot"),
        migrations.AlterField(
            model_name="inventoryitem",
            name="slot",
            field=models.CharField("Место", max_length=16, choices=[(slot, slot) for slot in SLOTS]),
        ),
        migrations.AddConstraint(
            model_name="inventoryitem",
            constraint=models.CheckConstraint(condition=models.Q(slot__in=SLOTS), name="inventory_valid_slot"),
        ),
    ]
