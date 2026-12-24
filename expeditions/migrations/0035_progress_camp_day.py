from datetime import timedelta, timezone

from django.db import migrations, models
from django.utils.timezone import now


def mark_camps(apps, schema_editor):
    # Уже стоящие у костра получат лечение со следующей игровой полуночи.
    db = schema_editor.connection.alias
    assignments = apps.get_model("expeditions", "Assignment").objects.using(db)
    runs = apps.get_model("expeditions", "Progress").objects.using(db)
    today = now().astimezone(timezone(timedelta(hours=4))).date()
    maps = assignments.filter(ended_at=None).values_list("pk", "maze__placements")
    for assignment_id, placements in maps.iterator():
        camps = [cell["index"] for cell in placements if cell["type"] == "CAMP"]
        runs.filter(assignment_id=assignment_id, finished_at=None, position__in=camps).update(camp_day=today)


class Migration(migrations.Migration):
    dependencies = [("expeditions", "0034_signed_manual_grants")]

    operations = [
        migrations.AddField(
            model_name="progress",
            name="camp_day",
            field=models.DateField(null=True, verbose_name="День прибытия или последнего отдыха у костра"),
        ),
        migrations.RunPython(mark_camps, migrations.RunPython.noop),
    ]
