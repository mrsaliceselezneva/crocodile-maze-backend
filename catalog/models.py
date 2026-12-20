from sys import float_info

from django.core.validators import MinValueValidator
from django.db import models


class ItemCategory(models.TextChoices):
    WEAPON = "WEAPON", "Оружие"
    ARMOR = "ARMOR", "Броня"
    ACCESSORY = "ACCESSORY", "Аксессуар"
    CONSUMABLE = "CONSUMABLE", "Зелье"


class ItemSize(models.TextChoices):
    SMALL = "SMALL", "Маленький"
    LARGE = "LARGE", "Большой"


class ActionType(models.TextChoices):
    QUICK = "QUICK", "Быстрое"
    FULL = "FULL", "Полное"


class ItemRarity(models.TextChoices):
    COMMON = "COMMON", "Обычный"
    UNCOMMON = "UNCOMMON", "Необычный"
    RARE = "RARE", "Редкий"
    EPIC = "EPIC", "Эпический"
    LEGENDARY = "LEGENDARY", "Легендарный"


class ItemTemplate(models.Model):
    Category = ItemCategory
    Rarity = ItemRarity

    name = models.CharField("Название", max_length=150)
    description = models.TextField("Описание", blank=True, default="")
    image = models.ImageField("Изображение", upload_to="items/", blank=True)
    category = models.CharField("Категория", max_length=16, choices=Category.choices)
    rarity = models.CharField(
        "Редкость", max_length=16, choices=Rarity.choices, default=Rarity.COMMON
    )
    size = models.CharField("Размер", max_length=5, choices=ItemSize.choices, default=ItemSize.SMALL)
    action_type = models.CharField(
        "Тип действия", max_length=5, choices=ActionType.choices, default=ActionType.QUICK
    )
    damage = models.PositiveIntegerField(
        "Урон", null=True, blank=True, validators=[MinValueValidator(1)]
    )
    defense = models.PositiveIntegerField(
        "Защита", null=True, blank=True, validators=[MinValueValidator(1)]
    )
    is_usable = models.BooleanField("Можно использовать", default=False)
    is_equippable = models.BooleanField("Можно экипировать", default=False)
    equipment_slot = models.SlugField("Слот экипировки", max_length=64, blank=True, default="")
    is_active = models.BooleanField("Активен", default=True)
    is_archived = models.BooleanField("В архиве", default=False)
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Шаблон предмета"
        verbose_name_plural = "Шаблоны предметов"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(name__regex=r"\S"), name="catalog_item_name_not_blank"
            ),
            models.CheckConstraint(
                condition=models.Q(category__in=[*ItemCategory.values, "KEY", "OTHER"]),
                name="catalog_item_category",
            ),
            models.CheckConstraint(
                condition=models.Q(rarity__in=ItemRarity.values), name="catalog_item_rarity"
            ),
            models.CheckConstraint(
                condition=models.Q(size__in=ItemSize.values), name="catalog_item_size"
            ),
            models.CheckConstraint(
                condition=models.Q(action_type__in=ActionType.values), name="catalog_item_action_type"
            ),
            models.CheckConstraint(
                condition=~models.Q(category=ItemCategory.WEAPON) | models.Q(equipment_slot="hands"),
                name="catalog_weapon_hands",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(category="WEAPON", damage__isnull=False, damage__gte=1, defense=None)
                    | models.Q(category="ARMOR", defense__isnull=False, defense__gte=1, damage=None)
                    | (~models.Q(category__in=["WEAPON", "ARMOR"]) & models.Q(damage=None, defense=None))
                ),
                name="catalog_item_combat_stats",
            ),
            models.CheckConstraint(
                condition=models.Q(is_archived=False) | models.Q(is_active=False),
                name="catalog_item_archived_inactive",
            ),
            models.CheckConstraint(
                condition=models.Q(is_equippable=False, equipment_slot="")
                | models.Q(is_equippable=True, equipment_slot__regex=r"^[a-zA-Z0-9_-]+$"),
                name="catalog_item_equipment_slot",
            ),
        ]

    @property
    def hands_required(self) -> int:
        if self.category != ItemCategory.WEAPON:
            return 0
        return 2 if self.size == ItemSize.LARGE else 1

    @property
    def fits_in_pocket(self) -> bool:
        return self.size == ItemSize.SMALL

    def __str__(self) -> str:
        return self.name


class ItemEffect(models.Model):
    item = models.ForeignKey(ItemTemplate, related_name="effects", on_delete=models.CASCADE)
    code = models.SlugField("Код эффекта", max_length=64, db_index=False)
    value = models.FloatField("Значение")

    class Meta:
        verbose_name = "Эффект предмета"
        verbose_name_plural = "Эффекты предмета"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["item", "code"], name="catalog_unique_item_effect"),
            models.CheckConstraint(
                condition=models.Q(code__regex=r"^[a-zA-Z0-9_-]+$"), name="catalog_effect_code"
            ),
            models.CheckConstraint(
                condition=models.Q(value__gte=-float_info.max, value__lte=float_info.max),
                name="catalog_effect_finite_value",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.code} {self.value:g}"
