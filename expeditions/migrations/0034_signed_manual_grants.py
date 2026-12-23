from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("expeditions", "0033_revealed_mimics"),
    ]

    operations = [
        migrations.RemoveConstraint(
            model_name="stepgrant",
            name="step_grant_positive",
        ),
        migrations.AlterField(
            model_name="stepgrant",
            name="amount",
            field=models.IntegerField(verbose_name="Изменение баланса"),
        ),
        migrations.AddConstraint(
            model_name="stepgrant",
            constraint=models.CheckConstraint(
                condition=models.Q(amount__range=(-2_147_483_647, 2_147_483_647)) & ~models.Q(amount=0),
                name="step_grant_signed_amount",
            ),
        ),
    ]
