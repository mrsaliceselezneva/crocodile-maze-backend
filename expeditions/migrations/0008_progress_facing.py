from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("expeditions", "0007_monster_experience")]

    operations = [
        # visited сохраняет только первые посещения. Курс старого прохождения неизвестен.
        migrations.AddField(
            model_name="progress",
            name="facing",
            field=models.CharField(default="UP", max_length=5, verbose_name="Направление взгляда"),
        ),
        migrations.AddConstraint(
            model_name="progress",
            constraint=models.CheckConstraint(
                condition=models.Q(facing__in=["UP", "DOWN", "LEFT", "RIGHT"]),
                name="progress_valid_facing",
            ),
        ),
    ]
