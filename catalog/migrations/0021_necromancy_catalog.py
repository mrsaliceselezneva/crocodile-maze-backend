"""Дополнение заполненного каталога. На чистой установке шаблоны создаёт init_release."""
from pathlib import Path

from django.core.files.base import ContentFile
from django.db import migrations


SPELLS = {
    "drain": ("Кража жизни", "Отдай 1 здоровье. Верни столько, сколько потерял враг.", "UNCOMMON", 2, 2),
    "raise": ("Поднять скелета", "У останков отдай 1 здоровье за союзника. До трёх раз он нанесёт 2 урона за 1 здоровье.",
              "UNCOMMON", 0, 1),
    "bone": ("Костяной щит", "Отдай 1 здоровье. Щит примет до 2 урона от первого попадания на следующем ходу врага.",
             "COMMON", 0, 1),
}


def install(apps, schema_editor):
    db = schema_editor.connection.alias
    items = apps.get_model("catalog", "ItemTemplate").objects.using(db)
    enemies = apps.get_model("catalog", "MonsterTemplate").objects.using(db)
    attacks = apps.get_model("catalog", "MonsterAttack").objects.using(db)
    if not items.exists() and not enemies.exists():
        return

    created = []

    def illustrate(row, key):
        filename = f"{key}.png"
        art = Path(__file__).resolve().parents[1] / "art" / filename
        row.image.save(filename, ContentFile(art.read_bytes()), save=False)
        created.append(row.image)
        row.save(using=db, update_fields=["image"])

    try:
        for key, (name, description, rarity, damage, mana) in SPELLS.items():
            if items.filter(name__iexact=name).exists():
                continue
            spell = items.create(
                name=name, description=description, category="SPELL", rarity=rarity, damage=damage,
                mana_cost=mana, magic_effect=key.upper(), allowed_stats=["intellect"],
                size="SMALL", action_type="QUICK", is_usable=True,
            )
            illustrate(spell, key)
        if not enemies.filter(name__iexact="Некромант").exists():
            enemy = enemies.create(
                name="Некромант", intelligence="SMART", radius=3, health=7, defense=1, coins=8,
                strength=1, dexterity=2, intellect=5,
                description="Зелёный огонь на посохе вспыхивает, когда чародей крадёт твоё здоровье.",
            )
            for effect, value, speed, stats in (
                ("DRAIN", 2, 2, ["intellect"]), ("POISON", 1, 2, ["dexterity"]), ("DEFENSE", 2, 1, []),
            ):
                attacks.create(monster=enemy, effect=effect, value=value, speed=speed, allowed_stats=stats)
            illustrate(enemy, "necromancer")
    except Exception:
        for image in created:
            image.storage.delete(image.name)
        raise


class Migration(migrations.Migration):
    dependencies = [("catalog", "0020_maze_adventures")]
    operations = [migrations.RunPython(install, migrations.RunPython.noop)]
