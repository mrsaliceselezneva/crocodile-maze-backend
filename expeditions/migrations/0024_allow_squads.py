from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("expeditions", "0023_extra_day")]

    operations = [
        migrations.AddField(
            model_name="studygroup",
            name="allow_squads",
            field=models.BooleanField("Разрешить отряды", default=False, db_default=False),
        ),
    ]
