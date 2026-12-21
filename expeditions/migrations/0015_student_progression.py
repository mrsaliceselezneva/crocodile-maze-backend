from itertools import batched

from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def check_foreign_keys_now(schema_editor):
    # В одной транзакции меняются строки и CHECK таблицы. PostgreSQL запрещает
    # ALTER TABLE, если после UPDATE остались отложенные проверки внешних ключей.
    if schema_editor.connection.vendor == "postgresql":
        schema_editor.execute("SET CONSTRAINTS ALL IMMEDIATE")


def lower_base_health(apps, schema_editor):
    check_foreign_keys_now(schema_editor)
    db = schema_editor.connection.alias
    stats = apps.get_model("expeditions", "StudentStats").objects.using(db)
    progress = apps.get_model("expeditions", "Progress").objects.using(db)
    gear = apps.get_model("inventory", "InventoryItem").objects.using(db)
    # Раньше максимум был 10 + 2 за каждый уровень, теперь 5 + 1 за тот же уровень.
    stats.update(max_health=models.F("max_health") / 2, revision=models.F("revision") + 1)

    wounded = (
        progress.select_for_update(of=("self",))
        .filter(finished_at=None, assignment__ended_at=None, wounds__gt=0)
        .only("student_id", "wounds", "battle", "actions").order_by("pk")
    )
    for batch in batched(wounded.iterator(chunk_size=500), 500):
        students = {run.student_id for run in batch}
        limits = dict(stats.filter(pk__in=students).values_list("pk", "max_health"))
        armor = gear.filter(inventory_id__in=students, slot__in=("armor_1", "armor_2"))
        for owner, snapshot in armor.values_list("inventory_id", "snapshot"):
            limits[owner] = limits.get(owner, 5) + sum(
                int(effect["value"]) for effect in snapshot.get("effects", []) if effect["code"] == "health"
            )
        changed = []
        for run in batch:
            if run.battle.get("defeated"):
                continue  # Только подтверждение возрождения снимает поражение.
            # У живого героя остаётся хотя бы 1 HP. Не переносим лишние раны
            # в следующее лечение или улучшение. У каждой карты свои раны.
            maximum_wounds = max(0, limits.get(run.student_id, 5) - 1)
            if run.wounds > maximum_wounds:
                run.wounds = maximum_wounds
                run.actions += 1
                changed.append(run)
        progress.bulk_update(changed, ["wounds", "actions"])


def restore_base_health(apps, schema_editor):
    check_foreign_keys_now(schema_editor)
    stats = apps.get_model("expeditions", "StudentStats").objects.using(schema_editor.connection.alias)
    if stats.filter(
        models.Q(strength__gt=6) | models.Q(dexterity__gt=6) | models.Q(intellect__gt=6) | models.Q(max_health__gt=10)
    ).exists():
        raise IrreversibleError("Уже куплены уровни, которые не поддерживает прежняя версия.")
    stats.update(max_health=models.F("max_health") * 2, revision=models.F("revision") + 1)


class Migration(migrations.Migration):
    dependencies = [
        ("expeditions", "0014_group_invitations"),
        ("inventory", "0003_compact_inventory"),
    ]

    operations = [
        migrations.RemoveConstraint(model_name="studentstats", name="student_stats_valid_levels"),
        migrations.AlterField(
            model_name="studentstats", name="strength",
            field=models.PositiveIntegerField(default=1, verbose_name="Сила"),
        ),
        migrations.AlterField(
            model_name="studentstats", name="dexterity",
            field=models.PositiveIntegerField(default=1, verbose_name="Ловкость"),
        ),
        migrations.AlterField(
            model_name="studentstats", name="intellect",
            field=models.PositiveIntegerField(default=1, verbose_name="Интеллект"),
        ),
        migrations.AlterField(
            model_name="studentstats", name="max_health",
            field=models.PositiveIntegerField(default=5, verbose_name="Максимум здоровья"),
        ),
        migrations.RunPython(lower_base_health, restore_base_health),
        migrations.AddConstraint(
            model_name="studentstats",
            constraint=models.CheckConstraint(
                condition=models.Q(
                    strength__gte=1, dexterity__gte=1, intellect__gte=1, max_health__gte=5,
                ),
                name="student_stats_valid_levels",
            ),
        ),
    ]
