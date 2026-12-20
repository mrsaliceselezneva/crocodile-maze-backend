from django.db import migrations, models


def quick_potions(apps, schema_editor):
    items = apps.get_model("catalog", "ItemTemplate").objects.using(schema_editor.connection.alias)
    items.filter(category="CONSUMABLE", action_type="FULL").update(action_type="QUICK")


class Migration(migrations.Migration):
    dependencies = [("catalog", "0009_shield")]

    operations = [
        # При откате нельзя отличить исправленные шаблоны от изначально быстрых.
        migrations.RunPython(quick_potions, migrations.RunPython.noop),
        migrations.AddConstraint(
            model_name="itemtemplate",
            constraint=models.CheckConstraint(
                condition=~models.Q(category="CONSUMABLE") | models.Q(action_type="QUICK"),
                name="catalog_quick_potion",
            ),
        ),
    ]
