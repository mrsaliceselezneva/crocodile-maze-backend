from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("catalog", "0012_monster_numeric_fields")]

    operations = [
        migrations.AddField(
            model_name="itemtemplate",
            name="armor_part",
            field=models.CharField(
                blank=True, default="", max_length=6, verbose_name="Часть брони",
                choices=[("HELMET", "Шлем"), ("BODY", "Доспех"), ("BOOTS", "Ботинки")],
            ),
        ),
        migrations.AddConstraint(
            model_name="itemtemplate",
            constraint=models.CheckConstraint(
                condition=models.Q(armor_part="")
                | models.Q(category="ARMOR", armor_part="BODY")
                | models.Q(category="ARMOR", armor_part__in=["HELMET", "BOOTS"], size="SMALL"),
                name="catalog_item_armor_part",
            ),
        ),
    ]
