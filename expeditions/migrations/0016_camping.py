from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("expeditions", "0015_student_progression")]

    operations = [
        migrations.AddField(
            model_name="progress", name="tent_day",
            field=models.DateField(null=True, verbose_name="Дата установки палатки"),
        ),
        migrations.AddField(
            model_name="progress", name="mimic_looted", field=models.BooleanField(default=False),
        ),
    ]
