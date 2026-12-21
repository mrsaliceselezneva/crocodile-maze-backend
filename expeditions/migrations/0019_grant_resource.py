from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("expeditions", "0018_group_mimic_weapons")]

    operations = [
        migrations.AddField(
            model_name="stepgrant",
            name="resource",
            field=models.CharField(
                "Ресурс", choices=[("STEPS", "Шаги"), ("COINS", "Золото"), ("POINTS", "Баллы развития")],
                default="STEPS", max_length=6,
            ),
        ),
        migrations.AddConstraint(
            model_name="stepgrant",
            constraint=models.CheckConstraint(
                condition=models.Q(resource__in=["STEPS", "COINS", "POINTS"]), name="step_grant_valid_resource",
            ),
        ),
    ]
