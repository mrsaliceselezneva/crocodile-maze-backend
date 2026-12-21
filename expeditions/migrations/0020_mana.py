from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("expeditions", "0019_grant_resource")]

    operations = [
        migrations.AddField(
            model_name="studentstats", name="max_mana",
            field=models.PositiveIntegerField("Максимум маны", default=5),
        ),
        migrations.AddConstraint(
            model_name="studentstats",
            constraint=models.CheckConstraint(condition=models.Q(max_mana__gte=5), name="student_min_mana"),
        ),
        migrations.AddField(
            model_name="progress", name="mana_spent",
            field=models.PositiveBigIntegerField("Потраченная мана", default=0),
        ),
    ]
