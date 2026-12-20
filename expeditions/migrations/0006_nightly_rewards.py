from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("expeditions", "0005_monster_patrols")]

    operations = [
        migrations.AddField(
            model_name="codeforcessync", name="settled_day",
            field=models.DateField("Последние рассчитанные сутки по Москве", null=True),
        ),
        migrations.AddField(
            model_name="codeforcessync", name="scan_day",
            field=models.DateField("Сутки незавершённого обхода", null=True),
        ),
        migrations.AddField(
            model_name="codeforcessync", name="staged",
            field=models.JSONField("Первая и последняя принятые отправки задач за сутки", default=dict),
        ),
    ]
