from django.db import migrations, models


def remember_open_battles(apps, schema_editor):
    db = schema_editor.connection.alias
    assignments = apps.get_model("expeditions", "Assignment").objects.using(db)
    runs = apps.get_model("expeditions", "Progress").objects.using(db)
    mimics = set(apps.get_model("catalog", "MonsterTemplate").objects.using(db)
                 .filter(kind="MIMIC").values_list("pk", flat=True))
    games = assignments.filter(maze__isnull=False, pk__in=runs.exclude(battle={}).values("assignment_id"))
    for game in games.select_related("maze").iterator():
        homes = {obj["index"] for obj in game.maze.placements if obj.get("monster_id") in mimics}
        battles = runs.filter(assignment_id=game.pk).exclude(battle={}).values_list("battle", "position")
        active = {battle.get("home", position) for battle, position in battles if not battle.get("defeated")}
        if active & homes:
            assignments.filter(pk=game.pk).update(revealed_mimics=sorted(active & homes))


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0021_necromancy_catalog"),
        ("expeditions", "0032_maze_adventures"),
    ]
    operations = [
        migrations.AddField(
            model_name="assignment",
            name="revealed_mimics",
            field=models.JSONField(default=list, db_default=[], verbose_name="Мимики, уже раскрывшие себя"),
        ),
        migrations.RunPython(remember_open_battles, migrations.RunPython.noop),
    ]
