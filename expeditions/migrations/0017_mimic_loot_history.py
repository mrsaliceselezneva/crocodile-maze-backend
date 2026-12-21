from collections import defaultdict

from django.db import migrations
from django.db.models import Exists, OuterRef, Prefetch


def mark_previous_drops(apps, schema_editor):
    db = schema_editor.connection.alias
    assignments = apps.get_model("expeditions", "Assignment").objects.using(db)
    runs = apps.get_model("expeditions", "Progress").objects.using(db)
    pending = apps.get_model("inventory", "PendingLoot").objects.using(db)
    weapons = apps.get_model("catalog", "ItemTemplate").objects.using(db).filter(category="WEAPON")
    rewards = apps.get_model("catalog", "MonsterReward").objects.using(db)

    # У ещё не разобранной добычи есть прямая ссылка на прохождение и снимок предмета.
    offered = pending.filter(progress_id__isnull=False, snapshot__category="WEAPON")
    runs.filter(pk__in=offered.values("progress_id")).update(mimic_looted=True)

    # В старом журнале побед нет номера назначения. Не лишаем ученика шанса,
    # когда одному и тому же событию соответствуют сразу несколько карт.
    drops = defaultdict(list)
    # В журнале записано название, но нет категории. Если шаблон редактировали
    # уже после победы, подтвердить его прежнюю категорию без снимка нельзя.
    history = rewards.filter(Exists(weapons.filter(pk=OuterRef("item_id"), updated_at__lte=OuterRef("created_at"))))
    for pk, player, monster, when in history.values_list("pk", "player_id", "monster_id", "created_at").iterator():
        drops[player].append((pk, monster, when))
    if not drops:
        return
    affected = runs.filter(student_id__in=drops).only("assignment_id", "student_id", "finished_at")
    maps = (
        assignments.filter(pk__in=affected.values("assignment_id"), maze__isnull=False)
        .select_related("maze").only("created_at", "ended_at", "maze__placements")
        .prefetch_related(Prefetch("progress", queryset=affected))
    )
    candidates = {}
    for game in maps.iterator(chunk_size=100):
        monsters = {obj.get("monster_id") for obj in game.maze.placements}
        for run in game.progress.all():
            for pk, monster, when in drops[run.student_id]:
                if run.finished_at and run.finished_at < when:
                    continue
                if monster in monsters and game.created_at <= when and (not game.ended_at or when < game.ended_at):
                    candidates[pk] = run.pk if pk not in candidates else None
    runs.filter(pk__in={pk for pk in candidates.values() if pk is not None}).update(mimic_looted=True)


class Migration(migrations.Migration):
    dependencies = [
        ("expeditions", "0016_camping"),
        ("inventory", "0004_immediate_loot"),
    ]

    operations = [migrations.RunPython(mark_previous_drops, migrations.RunPython.noop)]
