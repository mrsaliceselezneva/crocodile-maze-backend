from django.conf import settings
from django.db import models

HANDS = ("right_hand", "left_hand")
POCKETS = ("pocket_1", "pocket_2")
BAG = tuple(f"bag_{index}" for index in range(1, 7))
SLOTS = (*HANDS, *POCKETS, *BAG, "armor", "accessory")


class Inventory(models.Model):
    owner = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True
    )
    issued_at = models.DateTimeField("Получен стартовый набор", auto_now_add=True)

    class Meta:
        verbose_name = "Инвентарь"
        verbose_name_plural = "Инвентари"


class InventoryItem(models.Model):
    inventory = models.ForeignKey(Inventory, on_delete=models.CASCADE, related_name="items")
    slot = models.CharField("Место", max_length=16, choices=[(slot, slot) for slot in SLOTS])
    snapshot = models.JSONField("Характеристики при выдаче", editable=False)
    image = models.ImageField("Изображение", upload_to="inventory/", blank=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Предмет игрока"
        verbose_name_plural = "Предметы игроков"
        constraints = [
            models.CheckConstraint(condition=models.Q(slot__in=SLOTS), name="inventory_valid_slot"),
        ]
