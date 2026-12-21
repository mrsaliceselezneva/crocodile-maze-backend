from django.db import migrations, models


def prepare_legacy_chances(apps, schema_editor):
    # Старые значения сохраняются. Для созданных после перехода мимиков при
    # откате нужен допустимый процент, иначе старое ограничение не восстановится.
    monsters = apps.get_model("catalog", "MonsterTemplate").objects.using(schema_editor.connection.alias)
    monsters.filter(kind="MONSTER").update(legacy_drop_chance=0)
    monsters.filter(kind="MIMIC", legacy_drop_chance=0).update(legacy_drop_chance=1)


class Migration(migrations.Migration):
    dependencies = [("catalog", "0013_itemtemplate_armor_part")]

    operations = [
        migrations.RemoveConstraint(model_name="monstertemplate", name="catalog_monster_drop"),
        migrations.RenameField(model_name="monstertemplate", old_name="drop_chance", new_name="legacy_drop_chance"),
        migrations.AlterField(
            model_name="monstertemplate", name="legacy_drop_chance",
            field=models.PositiveSmallIntegerField(default=0, editable=False, verbose_name="Прежний шанс выпадения, %"),
        ),
        migrations.RunPython(migrations.RunPython.noop, prepare_legacy_chances),
        migrations.AddConstraint(
            model_name="monstertemplate",
            constraint=models.CheckConstraint(
                condition=(
                    models.Q(kind="MONSTER", drop_item=None) | models.Q(kind="MIMIC", drop_item__isnull=False)
                ) & models.Q(legacy_drop_chance__lte=100),
                name="catalog_monster_drop",
            ),
        ),
    ]
