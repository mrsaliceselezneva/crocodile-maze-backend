from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("expeditions", "0038_private_games"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="studygroup",
            name="players",
            field=models.ManyToManyField(blank=True, related_name="player_groups", to=settings.AUTH_USER_MODEL),
        ),
    ]
