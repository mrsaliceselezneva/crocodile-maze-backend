from django.conf import settings
from django.db import models, transaction
from django.db.models.signals import post_delete
from django.dispatch import receiver

HANDS = ("right_hand", "left_hand")
POCKETS = ("pocket_1", "pocket_2")
# Базовые ячейки есть у любого игрока. Остальные открывает постоянная сила.
BAG = ("bag_1", "bag_2", "bag_3")
BAG_PATTERN = r"^bag_[1-9][0-9]{0,8}$"
# Большой доспех занимает первую ячейку и одну из двух соседних по выбору.
ARMOR = ("armor_1", "armor_2", "armor_3")
SPELLBOOK = ("spell_1", "spell_2", "spell_3", "spell_4")
FIXED_SLOTS = (*HANDS, *POCKETS, *ARMOR, *SPELLBOOK)
COMPANION_BAG = BAG[:2]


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
    slot = models.CharField("Место", max_length=16)
    snapshot = models.JSONField("Характеристики при выдаче", editable=False)
    image = models.ImageField("Изображение", upload_to="inventory/", blank=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Предмет игрока"
        verbose_name_plural = "Предметы игроков"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(slot__in=FIXED_SLOTS) | models.Q(slot__regex=BAG_PATTERN),
                name="inventory_valid_slot",
            ),
        ]


class CompanionItem(models.Model):
    """Вещь остаётся у владельца даже после исчезновения компаньона."""

    inventory = models.ForeignKey(Inventory, on_delete=models.CASCADE, related_name="companion_items")
    slot = models.CharField("Место", max_length=16)
    snapshot = models.JSONField("Характеристики при выдаче", editable=False)
    image = models.ImageField("Изображение", upload_to="inventory/", blank=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Предмет компаньона"
        verbose_name_plural = "Предметы компаньонов"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(slot__in=(*HANDS, *COMPANION_BAG)), name="companion_valid_slot",
            ),
            models.UniqueConstraint(fields=("inventory", "slot"), name="companion_unique_slot"),
        ]


class PendingLoot(models.Model):
    """Выбор сразу после победы. Прежние записи без прохождения остаются архивными."""

    inventory = models.ForeignKey(Inventory, on_delete=models.CASCADE, related_name="pending")
    progress = models.OneToOneField(
        "expeditions.Progress", on_delete=models.CASCADE, null=True, related_name="loot",
    )
    membership = models.ForeignKey(
        "expeditions.Membership", on_delete=models.CASCADE, null=True, related_name="+",
    )
    snapshot = models.JSONField("Характеристики при выдаче", editable=False)
    image = models.ImageField("Изображение", upload_to="inventory/", blank=True)

    class Meta:
        ordering = ["id"]
        verbose_name = "Отложенная добыча"
        verbose_name_plural = "Отложенная добыча"


@receiver(post_delete, sender=InventoryItem)
@receiver(post_delete, sender=PendingLoot)
@receiver(post_delete, sender=CompanionItem)
def clear_unused_image(sender, instance: InventoryItem | PendingLoot | CompanionItem, using: str, **kwargs) -> None:
    name = instance.image.name
    if not name or not name.startswith("inventory/"):
        return
    storage = instance.image.storage

    def remove() -> None:
        # При получении добычи и при обмене один и тот же файл переходит между таблицами.
        for model in (InventoryItem, PendingLoot, CompanionItem):
            if model.objects.using(using).filter(image=name).exists():
                return
        storage.delete(name)

    transaction.on_commit(remove, using=using, robust=True)
