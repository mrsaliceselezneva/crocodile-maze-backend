from pathlib import Path
from typing import Any
from uuid import uuid4

from django.db import transaction

from catalog.models import ItemCategory, ItemRarity, ItemTemplate, MonsterReward
from core.management_api import StateConflict

from .models import Inventory, InventoryItem, PendingLoot
from .rules import free_slot
from .services import get_inventory, get_items
from .starter import POTION

PRICES = {
    ItemRarity.COMMON: 4,
    ItemRarity.UNCOMMON: 8,
    ItemRarity.RARE: 16,
    ItemRarity.EPIC: 16,
    ItemRarity.LEGENDARY: 16,
}
OFFER_FIELDS = (
    "name", "category", "rarity", "size", "description", "damage", "defense", "action_type",
)
NO_SPACE = "Освободи место в рюкзаке. Большому предмету нужны две соседние ячейки."


def _snapshot(template: ItemTemplate) -> dict[str, Any]:
    return {
        "id": template.pk,
        "illustration": None,
        **{key: getattr(template, key) for key in OFFER_FIELDS},
        "effects": [{"code": effect.code, "value": effect.value} for effect in template.effects.all()],
        "hands_required": template.hands_required,
        "fits_in_pocket": template.fits_in_pocket,
    }


def _offer(
    item_id: int, snapshot: dict[str, Any], slot: str = "", *, has_image: bool = False
) -> dict[str, Any]:
    price = PRICES[snapshot["rarity"]]
    return {
        "id": item_id,
        "slot": slot,
        "price": price // 2 if slot else price,
        "illustration": snapshot.get("illustration"),
        "has_image": has_image,
        **{key: snapshot[key] for key in (*OFFER_FIELDS, "effects")},
    }


def wallet(user_id: int) -> dict[str, Any]:
    coins = Inventory.objects.filter(pk=user_id).values_list("coins", flat=True).first()
    pending = PendingLoot.objects.filter(inventory_id=user_id).exclude(
        snapshot__category=ItemCategory.ACCESSORY
    ).values_list("pk", "snapshot__name")
    return {"coins": coins or 0, "pending": [{"id": pk, "name": name} for pk, name in pending]}


def stock():
    return ItemTemplate.objects.filter(
        is_active=True, is_archived=False,
        category__in=(ItemCategory.WEAPON, ItemCategory.SHIELD, ItemCategory.ARMOR, ItemCategory.CONSUMABLE),
    )


def merchant(user_id: int) -> dict[str, Any]:
    templates = stock().prefetch_related("effects").order_by("name", "pk")
    return {
        "buy": [_offer(0, POTION)] + [
            _offer(row.pk, _snapshot(row), has_image=bool(row.image)) for row in templates
        ],
        "sell": [
            _offer(entry.pk, entry.snapshot, entry.slot, has_image=bool(entry.image))
            for entry in get_items(user_id)
        ],
    }


def _save_copy(entry: InventoryItem | PendingLoot, template: ItemTemplate | None) -> None:
    # При замене картинки в каталоге её старый файл удаляется.
    if template and template.image:
        name = f"{uuid4().hex}{Path(template.image.name).suffix}"
        try:
            with template.image.open("rb") as source:
                entry.image.save(name, source, save=False)
        except FileNotFoundError:
            # Пропавшая иллюстрация не должна лишать игрока самой вещи.
            pass
    entry.save()


@transaction.atomic
def trade(user_id: int, action: str, item_id: int) -> str:
    inventory, items = get_inventory(user_id)
    if action == "CLAIM":
        pending = inventory.pending.filter(pk=item_id).first()
        if pending is None or pending.snapshot["category"] == ItemCategory.ACCESSORY:
            raise StateConflict("Этой добычи нет или она уже получена.")
        entry = InventoryItem(inventory=inventory, snapshot=pending.snapshot, image=pending.image.name)
        slot = free_slot(items, entry)
        if not slot:
            raise StateConflict(NO_SPACE)
        entry.slot = slot
        entry.save()
        pending.delete()
        return f"Получено «{entry.snapshot['name']}»."

    if action == "SELL":
        owned = next((row for row in items if row.pk == item_id), None)
        if owned is None:
            raise StateConflict("Этого предмета нет в твоём рюкзаке.")
        price = PRICES[owned.snapshot["rarity"]] // 2
        owned.delete()
        inventory.coins += price
        message = f"Продано «{owned.snapshot['name']}» за {price} мон."
    elif action == "BUY":
        template = None
        if item_id == 0:
            snapshot = POTION
        else:
            template = stock().select_for_update().filter(pk=item_id).first()
            if template is None:
                raise StateConflict("Этого предмета больше нет у торговца.")
            snapshot = _snapshot(template)
        price = PRICES[snapshot["rarity"]]
        if inventory.coins < price:
            raise StateConflict("Не хватает монет.")
        entry = InventoryItem(inventory=inventory, snapshot=snapshot)
        slot = free_slot(items, entry)
        if not slot:
            raise StateConflict(NO_SPACE)
        entry.slot = slot
        _save_copy(entry, template)
        inventory.coins -= price
        message = f"Куплено «{snapshot['name']}» за {price} мон."
    else:
        raise StateConflict("Такой сделки нет.")
    inventory.save(update_fields=["coins"])
    return message


@transaction.atomic
def receive_reward(user_id: int, reward: MonsterReward) -> str:
    """Вызывается один раз в транзакции победы после award_victory."""
    if reward.player_id != user_id:
        raise StateConflict("Награда принадлежит другому игроку.")
    inventory, items = get_inventory(user_id)
    inventory.coins += reward.coins
    inventory.save(update_fields=["coins"])
    message = f"Получено {reward.coins} мон."
    if reward.item_id is None:
        return message

    template = ItemTemplate.objects.select_for_update().filter(pk=reward.item_id).first()
    if template is None:
        raise StateConflict("Предмет награды недоступен. Повтори действие.")
    if template.category == ItemCategory.ACCESSORY:
        return message
    entry = InventoryItem(inventory=inventory, snapshot=_snapshot(template))
    slot = free_slot(items, entry)
    if slot:
        entry.slot = slot
        _save_copy(entry, template)
        return f"{message} Получено «{template.name}»."
    pending = PendingLoot(inventory=inventory, snapshot=entry.snapshot)
    _save_copy(pending, template)
    return f"{message} Для «{template.name}» нет места. Освободи место и забери добычу."
