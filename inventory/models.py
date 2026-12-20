from django.conf import settings
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

HANDS = ("right_hand", "left_hand")
POCKETS = ("pocket_1", "pocket_2")
BAG = tuple(f"bag_{index}" for index in range(1, 7))
SLOTS = (*HANDS, *POCKETS, *BAG, "armor", "accessory")


class Inventory(models.Model):
    owner = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, primary_key=True
    )
    issued_at = models.DateTimeField("Получен стартовый набор", auto_now_add=True)
    coins = models.PositiveBigIntegerField("Монеты", default=0)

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


class PendingLoot(models.Model):
    """Добыча, для которой пока нет подходящего места в рюкзаке."""

    inventory = models.ForeignKey(Inventory, on_delete=models.CASCADE, related_name="pending")
    snapshot = models.JSONField("Характеристики при выдаче", editable=False)
    image = models.ImageField("Изображение", upload_to="inventory/", blank=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Отложенная добыча"
        verbose_name_plural = "Отложенная добыча"


@receiver(post_delete, sender=InventoryItem)
@receiver(post_delete, sender=PendingLoot)
def clear_unused_image(sender, instance: InventoryItem | PendingLoot, using: str, **kwargs) -> None:
    name = instance.image.name
    if not name or not name.startswith("inventory/"):
        return
    storage = instance.image.storage

    def remove() -> None:
        # При получении отложенной добычи файл переходит к экземпляру игрока.
        for model in (InventoryItem, PendingLoot):
            if model.objects.using(using).filter(image=name).exists():
                return
        storage.delete(name)

    transaction.on_commit(remove, using=using, robust=True)
