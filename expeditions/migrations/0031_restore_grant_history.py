"""Переносим только подтверждённые награды. Балансы и состояние синхронизации не меняем."""

from datetime import timedelta, timezone
from itertools import batched

from django.db import migrations


def codeforces_grants(apps, db, grant):
    syncs = apps.get_model("expeditions", "CodeforcesSync").objects.using(db)
    rows = syncs.values_list("student_id", "bonus", "settled_day", "last_sync")
    for student, bonus, day, synced in rows.iterator():
        points = bonus.get("points") if isinstance(bonus, dict) else None
        if type(points) is not int or not 1 <= points // 10 <= 2**53 - 1:
            continue
        # Хранится сумма в десятых за всё время, в том числе уже потраченное.
        # Из последних суток известна именно выплата, а не только число задач.
        total = points // 10
        earned = bonus.get("earned")
        if (
            day and synced and synced.astimezone(timezone(timedelta(hours=4))).date() > day
            and type(earned) is int and 0 < earned <= total
        ):
            detail = f"За {day:%d.%m.%Y}"
            days = bonus.get("days")
            count = days.get(str(day.toordinal())) if isinstance(days, dict) else None
            if type(count) is int and count > 0:
                detail += f" · зачтено задач {count}"
            for resource in ("POINTS", "STEPS"):
                yield grant(student_id=student, source="CODEFORCES", resource=resource,
                            amount=earned, created_at=synced, detail=detail)
            total -= earned
        if total:
            for resource in ("POINTS", "STEPS"):
                yield grant(student_id=student, source="CODEFORCES", resource=resource, amount=total,
                            created_at=None, detail="Ранее начислено за задачи · общий итог без разбивки по дням")


def victory_grants(apps, db, grant):
    rewards = apps.get_model("catalog", "MonsterReward").objects.using(db)
    shares = apps.get_model("catalog", "MonsterRewardShare").objects.using(db)
    # В отряде player на общей записи — получатель добычи, ему нельзя добавлять
    # общую сумму поверх доли. Его аккаунт также мог быть удалён после победы.
    solo = rewards.filter(shares__isnull=True, player_id__isnull=False).values_list(
        "player_id", "coins", "points", "monster_name", "created_at",
    )
    squad = shares.values_list("player_id", "coins", "points", "reward__monster_name", "reward__created_at")
    for rows, suffix in ((solo, ""), (squad, " · в отряде")):
        for student, coins, points, name, created in rows.iterator():
            for resource, amount in (("COINS", coins), ("POINTS", points)):
                if amount:
                    yield grant(student_id=student, source="VICTORY", resource=resource,
                                amount=amount, created_at=created, detail=name + suffix)


def restore_history(apps, schema_editor):
    db = schema_editor.connection.alias
    grant = apps.get_model("expeditions", "AutomaticGrant")
    history = grant.objects.using(db)
    # Таблица только что создана. Миграция атомарная, после отката до 0030
    # уже записанные операции остаются на месте и повторять перенос нельзя.
    for source, restore in (("CODEFORCES", codeforces_grants), ("VICTORY", victory_grants)):
        if not history.filter(source=source).exists():
            for batch in batched(restore(apps, db, grant), 500):
                history.bulk_create(batch)


class Migration(migrations.Migration):
    dependencies = [
        ("expeditions", "0030_automatic_grants"),
        ("catalog", "0019_preserve_squad_rewards_on_user_deletion"),
    ]

    operations = [migrations.RunPython(restore_history, migrations.RunPython.noop)]
