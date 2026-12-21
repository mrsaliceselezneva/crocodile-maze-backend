import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("expeditions", "0010_camp_choice"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="StudentStats",
            fields=[
                ("student", models.OneToOneField(
                    on_delete=django.db.models.deletion.CASCADE,
                    primary_key=True, related_name="student_stats", serialize=False,
                    to=settings.AUTH_USER_MODEL,
                )),
                ("strength", models.PositiveSmallIntegerField(default=1, verbose_name="Сила")),
                ("dexterity", models.PositiveSmallIntegerField(default=1, verbose_name="Ловкость")),
                ("intellect", models.PositiveSmallIntegerField(default=1, verbose_name="Интеллект")),
                ("max_health", models.PositiveSmallIntegerField(default=10, verbose_name="Максимум здоровья")),
                ("points", models.PositiveBigIntegerField(default=0, verbose_name="Баллы развития")),
                ("revision", models.PositiveBigIntegerField(default=0, verbose_name="Версия характеристик")),
            ],
            options={
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(
                            strength__range=(1, 6), dexterity__range=(1, 6), intellect__range=(1, 6),
                            max_health__in=(10, 12, 14, 16, 18, 20),
                        ),
                        name="student_stats_valid_levels",
                    ),
                ],
            },
        ),
    ]
