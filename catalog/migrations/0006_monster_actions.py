from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def normalize_actions(apps, schema_editor):
    alias = schema_editor.connection.alias
    attacks = apps.get_model("catalog", "MonsterAttack").objects.using(alias)
    monsters = apps.get_model("catalog", "MonsterTemplate").objects.using(alias)
    attacks.filter(speed__gt=2).update(speed=2)
    monsters.filter(kind="MIMIC").exclude(intelligence="STATIC").update(intelligence="STATIC")
    # PostgreSQL требует завершить отложенные проверки внешних ключей перед ALTER TABLE.
    schema_editor.connection.check_constraints()


def check_legacy_actions(apps, schema_editor):
    attacks = apps.get_model("catalog", "MonsterAttack").objects.using(
        schema_editor.connection.alias
    )
    if attacks.exclude(effect__in=["DAMAGE", "DEFENSE"], description__regex=r"\S").exists():
        raise IrreversibleError(
            "Для возврата к 0005 нужны действия с описанием и эффектом DAMAGE или DEFENSE."
        )


class Migration(migrations.Migration):
    dependencies = [("catalog", "0005_monster_rewards")]

    operations = [
        migrations.RemoveConstraint(
            model_name="monsterattack", name="catalog_attack_name_not_blank"
        ),
        migrations.RemoveConstraint(model_name="monsterattack", name="catalog_attack_effect"),
        migrations.RemoveConstraint(model_name="monsterattack", name="catalog_attack_stats"),
        migrations.RemoveConstraint(
            model_name="monstertemplate", name="catalog_monster_intelligence"
        ),
        migrations.RenameField(model_name="monsterattack", old_name="name", new_name="description"),
        migrations.AlterField(
            model_name="monsterattack",
            name="description",
            field=models.CharField(blank=True, default="", max_length=150, verbose_name="Описание"),
        ),
        migrations.AlterField(
            model_name="monsterattack",
            name="effect",
            field=models.CharField(
                choices=[
                    ("DAMAGE", "Удар"),
                    ("DEFENSE", "Защита"),
                    ("COLD_DAMAGE", "Урон холодом"),
                    ("FIRE", "Огонь"),
                    ("POISON", "Отравление"),
                    ("HEAL", "Лечение"),
                ],
                max_length=11,
                verbose_name="Эффект",
            ),
        ),
        migrations.AlterField(
            model_name="monsterattack",
            name="speed",
            field=models.PositiveIntegerField(
                choices=[(1, "Быстрое"), (2, "Полное")], verbose_name="Скорость"
            ),
        ),
        migrations.AlterField(
            model_name="monstertemplate",
            name="intelligence",
            field=models.CharField(
                choices=[
                    ("STATIC", "0 — Статичный"),
                    ("MOBILE", "1 — Подвижный"),
                    ("SMART", "2 — Умный"),
                ],
                default="MOBILE",
                max_length=6,
                verbose_name="Интеллект",
            ),
        ),
        migrations.RunPython(normalize_actions, check_legacy_actions),
        migrations.AddConstraint(
            model_name="monsterattack",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    effect__in=["DAMAGE", "DEFENSE", "COLD_DAMAGE", "FIRE", "POISON", "HEAL"]
                ),
                name="catalog_attack_effect",
            ),
        ),
        migrations.AddConstraint(
            model_name="monsterattack",
            constraint=models.CheckConstraint(
                condition=models.Q(value__gte=1, speed__in=[1, 2]), name="catalog_attack_stats"
            ),
        ),
        migrations.AddConstraint(
            model_name="monstertemplate",
            constraint=models.CheckConstraint(
                condition=models.Q(intelligence__in=["STATIC", "MOBILE", "SMART"]),
                name="catalog_monster_intelligence",
            ),
        ),
        migrations.AddConstraint(
            model_name="monstertemplate",
            constraint=models.CheckConstraint(
                condition=~models.Q(kind="MIMIC") | models.Q(intelligence="STATIC"),
                name="catalog_mimic_static",
            ),
        ),
    ]
