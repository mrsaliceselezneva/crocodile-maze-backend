from datetime import datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

from django.db import transaction
from django.db.models import QuerySet

from catalog.models import ItemCategory, ItemRarity, ItemTemplate, MonsterReward
from core.management_api import StateConflict
from expeditions.models import Membership, Progress

from .models import Inventory, InventoryItem, PendingLoot
from .rules import free_slot, playable_snapshot
from .services import active_runs, ensure_weapon, get_inventory, get_items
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
    snapshot = playable_snapshot(snapshot)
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
    return {"coins": coins or 0}


def active_loot(user_id: int, now: datetime) -> QuerySet[PendingLoot]:
    # Выбор привязан к действующему прохождению и членству на момент победы.
    return PendingLoot.objects.filter(
        inventory_id=user_id, membership__student_id=user_id, progress__in=active_runs(user_id, now),
    ).exclude(snapshot__category=ItemCategory.ACCESSORY)


def loot_offer(loot: PendingLoot) -> dict[str, Any]:
    offer = _offer(loot.pk, loot.snapshot, has_image=bool(loot.image))
    return {**offer, "price": 0}


@transaction.atomic
def resolve_loot(
    user_id: int, loot: PendingLoot, action: str, discard_ids: list[int],
) -> str:
    """Вызывается после проверки карты, версии и блокировки ученика в play()."""
    if loot.inventory_id != user_id or not loot.progress_id:
        raise StateConflict("Выбор добычи недоступен.")
    name = loot.snapshot["name"]
    if action == "LEAVE" and not discard_ids:
        loot.delete()
        return f"Предмет «{name}» оставлен в лабиринте."
    if action != "TAKE" or len(discard_ids) > 2 or len(set(discard_ids)) != len(discard_ids):
        raise StateConflict("Проверь выбранные предметы.")
    inventory, items = get_inventory(user_id)
    removed = [item for item in items if item.pk in discard_ids]
    if len(removed) != len(discard_ids):
        raise StateConflict("Выбранных предметов уже нет в рюкзаке. Обнови инвентарь.")
    kept = [item for item in items if item.pk not in discard_ids]
    incoming = InventoryItem(
        inventory=inventory, snapshot=playable_snapshot(loot.snapshot), image=loot.image.name,
    )
    slot = free_slot(kept, incoming)
    if not slot:
        raise StateConflict(NO_SPACE)
    incoming.slot = slot
    if any(item.snapshot["category"] == ItemCategory.WEAPON for item in removed):
        ensure_weapon([*kept, incoming])
    # Сначала проверяем всю раскладку. До этого момента ни одна вещь не удаляется.
    if removed:
        inventory.items.filter(pk__in=discard_ids).delete()
    incoming.save()
    loot.delete()
    return f"Получено «{name}»."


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
    if action == "SELL":
        owned = next((row for row in items if row.pk == item_id), None)
        if owned is None:
            raise StateConflict("Этого предмета нет в твоём рюкзаке.")
        if owned.snapshot["category"] == ItemCategory.WEAPON:
            ensure_weapon([row for row in items if row.pk != item_id])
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
def receive_reward(user_id: int, reward: MonsterReward, *, progress: Progress | None = None) -> str:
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
    if not progress or progress.student_id != user_id or not progress.pk:
        raise StateConflict("Не удалось определить место получения добычи.")
    membership = Membership.objects.get(student_id=user_id, group_id=progress.assignment.group_id)
    pending = PendingLoot(
        inventory=inventory, snapshot=entry.snapshot, progress=progress, membership=membership,
    )
    _save_copy(pending, template)
    return f"{message} Для «{template.name}» нет места. Освободи место сейчас или оставь предмет."
