from django.db import migrations
from django.utils import timezone


def enchant_starter_staff(apps, schema_editor):
    # Обновляем только исходный шаблон. Снимки ранее выданных предметов остаются прежними.
    items = apps.get_model("catalog", "ItemTemplate").objects.using(schema_editor.connection.alias)
    items.filter(
        name="Посох грозы", description="В синем кристалле грохочет далёкий гром.",
        image="items/storm.png", category="WEAPON", rarity="RARE", size="LARGE",
        action_type="FULL", damage=4, allowed_stats=["intellect"], defense=None, effects__isnull=True,
        is_active=True, is_archived=False, is_equippable=True, equipment_slot="hands",
        is_usable=False, magic_effect="", mana_cost=0,
    ).update(magic_effect="THUNDER", mana_cost=2, updated_at=timezone.now())


class Migration(migrations.Migration):
    dependencies = [("catalog", "0016_spells")]
    operations = [migrations.RunPython(enchant_starter_staff, migrations.RunPython.noop)]
