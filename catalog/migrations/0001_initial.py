import django.core.validators
import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name="ItemTemplate",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("name", models.CharField(max_length=150, verbose_name="Название")),
                (
                    "description",
                    models.TextField(blank=True, default="", verbose_name="Описание"),
                ),
                (
                    "image",
                    models.ImageField(
                        blank=True, upload_to="items/", verbose_name="Изображение"
                    ),
                ),
                (
                    "category",
                    models.CharField(
                        choices=[
                            ("WEAPON", "Оружие"),
                            ("ARMOR", "Броня"),
                            ("ACCESSORY", "Аксессуар"),
                            ("CONSUMABLE", "Расходник"),
                            ("KEY", "Ключ"),
                            ("OTHER", "Другое"),
                        ],
                        max_length=16,
                        verbose_name="Категория",
                    ),
                ),
                (
                    "rarity",
                    models.CharField(
                        choices=[
                            ("COMMON", "Обычный"),
                            ("UNCOMMON", "Необычный"),
                            ("RARE", "Редкий"),
                            ("EPIC", "Эпический"),
                            ("LEGENDARY", "Легендарный"),
                        ],
                        default="COMMON",
                        max_length=16,
                        verbose_name="Редкость",
                    ),
                ),
                (
                    "max_stack",
                    models.PositiveIntegerField(
                        default=1,
                        validators=[django.core.validators.MinValueValidator(1)],
                        verbose_name="Максимум в стопке",
                    ),
                ),
                (
                    "is_usable",
                    models.BooleanField(
                        default=False, verbose_name="Можно использовать"
                    ),
                ),
                (
                    "is_equippable",
                    models.BooleanField(
                        default=False, verbose_name="Можно экипировать"
                    ),
                ),
                (
                    "equipment_slot",
                    models.SlugField(
                        blank=True,
                        default="",
                        max_length=64,
                        verbose_name="Слот экипировки",
                    ),
                ),
                (
                    "is_active",
                    models.BooleanField(default=True, verbose_name="Активен"),
                ),
                (
                    "is_archived",
                    models.BooleanField(default=False, verbose_name="В архиве"),
                ),
                (
                    "created_at",
                    models.DateTimeField(auto_now_add=True, verbose_name="Создан"),
                ),
                (
                    "updated_at",
                    models.DateTimeField(auto_now=True, verbose_name="Обновлён"),
                ),
            ],
            options={
                "verbose_name": "Шаблон предмета",
                "verbose_name_plural": "Шаблоны предметов",
                "constraints": [
                    models.CheckConstraint(
                        condition=models.Q(("name__regex", "\\S")),
                        name="catalog_item_name_not_blank",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "category__in",
                                [
                                    "WEAPON",
                                    "ARMOR",
                                    "ACCESSORY",
                                    "CONSUMABLE",
                                    "KEY",
                                    "OTHER",
                                ],
                            )
                        ),
                        name="catalog_item_category",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            (
                                "rarity__in",
                                ["COMMON", "UNCOMMON", "RARE", "EPIC", "LEGENDARY"],
                            )
                        ),
                        name="catalog_item_rarity",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("max_stack__gte", 1)),
                        name="catalog_item_positive_stack",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("is_archived", False),
                            ("is_active", False),
                            _connector="OR",
                        ),
                        name="catalog_item_archived_inactive",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(("equipment_slot", ""), ("is_equippable", False)),
                            models.Q(
                                ("equipment_slot__regex", "^[a-zA-Z0-9_-]+$"),
                                ("is_equippable", True),
                            ),
                            _connector="OR",
                        ),
                        name="catalog_item_equipment_slot",
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name="ItemEffect",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                (
                    "code",
                    models.SlugField(
                        db_index=False, max_length=64, verbose_name="Код эффекта"
                    ),
                ),
                ("value", models.FloatField(verbose_name="Значение")),
                (
                    "item",
                    models.ForeignKey(
                        on_delete=django.db.models.deletion.CASCADE,
                        related_name="effects",
                        to="catalog.itemtemplate",
                    ),
                ),
            ],
            options={
                "verbose_name": "Эффект предмета",
                "verbose_name_plural": "Эффекты предмета",
                "ordering": ["id"],
                "constraints": [
                    models.UniqueConstraint(
                        fields=("item", "code"), name="catalog_unique_item_effect"
                    ),
                    models.CheckConstraint(
                        condition=models.Q(("code__regex", "^[a-zA-Z0-9_-]+$")),
                        name="catalog_effect_code",
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ("value__gte", -1.7976931348623157e308),
                            ("value__lte", 1.7976931348623157e308),
                        ),
                        name="catalog_effect_finite_value",
                    ),
                ],
            },
        ),
    ]
