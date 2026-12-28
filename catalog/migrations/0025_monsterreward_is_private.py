from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("catalog", "0024_forged_and_banshee"),
    ]

    operations = [
        migrations.AddField(
            model_name="monsterreward",
            name="is_private",
            field=models.BooleanField(db_default=False, default=False, verbose_name="Личное прохождение"),
        ),
    ]
