"""Добавить новых мимиков в уже заполненный каталог, не меняя карты и старые шаблоны."""
from pathlib import Path

from django.core.files.base import ContentFile
from django.db import migrations


MIMICS = (
    ("satchel", "Сумка-проглот", "Хлопает клапаном и кусает за пальцы тех, кто ищет золото.",
     3, 0, (1, 2, 1), 2, [("DAMAGE", 1, 1, ["strength"])], "Ивовая палочка"),
    ("icebox", "Ледяной ларец", "Заковывает добычу в лёд, пока крышка покрывается новым слоем инея.",
     5, 2, (1, 1, 3), 5, [("COLD_DAMAGE", 2, 2, ["intellect"]), ("DEFENSE", 1, 1, [])], "Посох грозы"),
    ("brazier", "Хищная жаровня", "Раздувает угли и тянется к путнику огненным языком.",
     7, 1, (3, 1, 3), 6, [("FIRE", 2, 2, ["intellect"]), ("DAMAGE", 1, 1, ["strength"])], "Секира вулкана"),
)


def install(apps, schema_editor):
    db = schema_editor.connection.alias
    weapons = apps.get_model("catalog", "ItemTemplate").objects.using(db).filter(
        category="WEAPON", is_active=True, is_archived=False,
    ).order_by("pk")
    enemies = apps.get_model("catalog", "MonsterTemplate").objects.using(db)
    attacks = apps.get_model("catalog", "MonsterAttack").objects.using(db)
    fallback = weapons.first()
    if not fallback:
        return  # На новой установке шаблоны и оружие появятся вместе в init_release.
    created = []
    try:
        for key, name, description, health, defense, stats, coins, moves, drop in MIMICS:
            if enemies.filter(name__iexact=name).exists():
                continue
            enemy = enemies.create(
                name=name, description=description, kind="MIMIC", intelligence="STATIC", radius=0,
                health=health, defense=defense, strength=stats[0], dexterity=stats[1], intellect=stats[2],
                coins=coins, drop_item=weapons.filter(name__iexact=drop).first() or fallback,
            )
            for effect, value, speed, allowed in moves:
                attacks.create(monster=enemy, effect=effect, value=value, speed=speed, allowed_stats=allowed)
            art = Path(__file__).resolve().parents[1] / "art" / f"{key}.png"
            enemy.image.save(art.name, ContentFile(art.read_bytes()), save=False)
            created.append(enemy.image)
            enemy.save(using=db, update_fields=["image"])
    except Exception:
        for image in created:
            image.storage.delete(image.name)
        raise


class Migration(migrations.Migration):
    dependencies = [("catalog", "0021_necromancy_catalog")]
    operations = [migrations.RunPython(install, migrations.RunPython.noop)]
