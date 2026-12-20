import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("expeditions", "0008_progress_facing")]

    operations = [
        migrations.CreateModel(
            name="DailyShop",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("position", models.PositiveIntegerField("Клетка торговца")),
                ("day", models.DateField("День торговли (UTC+4)")),
                ("offers", models.JSONField("Товары и остатки")),
                ("assignment", models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name="shops",
                    to="expeditions.assignment",
                )),
            ],
            options={
                "constraints": [
                    models.UniqueConstraint(fields=("assignment", "position"), name="unique_shop_per_cell"),
                ],
            },
        ),
    ]
