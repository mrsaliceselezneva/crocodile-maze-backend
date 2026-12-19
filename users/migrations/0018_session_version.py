from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("users", "0017_registration_status"),
    ]

    operations = [
        migrations.AddField(
            model_name="user",
            name="session_version",
            field=models.PositiveIntegerField(default=0, editable=False),
        ),
    ]
