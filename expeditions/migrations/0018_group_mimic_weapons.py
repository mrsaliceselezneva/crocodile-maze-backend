from collections import defaultdict

from django.db import migrations, models
from django.db.models import Exists, OuterRef, Prefetch


def mark_previous_drops(apps, schema_editor):
    db = schema_editor.connection.alias
    assignments = apps.get_model("expeditions", "Assignment").objects.using(db)
    runs = apps.get_model("expeditions", "Progress").objects.using(db)
    pending = apps.get_model("inventory", "PendingLoot").objects.using(db)
    weapons = apps.get_model("catalog", "ItemTemplate").objects.using(db).filter(category="WEAPON")
    rewards = apps.get_model("catalog", "MonsterReward").objects.using(db)

    # В ожидающем решении известны и назначение, и клетка. У мимика она неизменна.
    cells = defaultdict(set)
    offered = pending.filter(progress_id__isnull=False, snapshot__category="WEAPON")
    for game, pos, placements in offered.values_list(
        "progress__assignment_id", "progress__position", "progress__assignment__maze__placements",
    ).iterator():
        if any(obj["index"] == pos and obj.get("monster_id") for obj in placements or []):
            cells[game].add(pos)

    # В старой истории нет ни назначения, ни клетки. При нескольких возможных
    # сундуках не снимаем награду наугад. Категорию изменённой вещи не угадываем.
    history = rewards.filter(Exists(weapons.filter(pk=OuterRef("item_id"), updated_at__lte=OuterRef("created_at"))))
    drops = defaultdict(list)
    for pk, player, monster, when in history.values_list("pk", "player_id", "monster_id", "created_at").iterator():
        drops[player].append((pk, monster, when))
    affected = runs.filter(student_id__in=drops).only("assignment_id", "student_id", "finished_at")
    maps = (
        assignments.filter(pk__in=affected.values("assignment_id"), maze__isnull=False)
        .select_related("maze").only("created_at", "ended_at", "maze__placements")
        .prefetch_related(Prefetch("progress", queryset=affected))
    )
    candidates = {}
    for game in maps.iterator(chunk_size=100):
        homes = defaultdict(list)
        for obj in game.maze.placements:
            if obj.get("monster_id"):
                homes[obj["monster_id"]].append(obj["index"])
        for run in game.progress.all():
            for pk, monster, when in drops[run.student_id]:
                if when < game.created_at or (game.ended_at and game.ended_at <= when):
                    continue
                if run.finished_at and run.finished_at < when:
                    continue
                for home in homes[monster]:
                    candidates[pk] = (game.pk, home) if pk not in candidates else None
    for target in candidates.values():
        if target is not None:
            cells[target[0]].add(target[1])
    for game_id, indices in cells.items():
        assignments.filter(pk=game_id).update(looted_mimics=sorted(indices))


class Migration(migrations.Migration):
    dependencies = [("expeditions", "0017_mimic_loot_history")]
    operations = [
        migrations.AddField(
            model_name="assignment", name="looted_mimics",
            field=models.JSONField(default=list, verbose_name="Клетки мимиков, уже отдавших оружие"),
        ),
        migrations.RunPython(mark_previous_drops, migrations.RunPython.noop),
    ]
