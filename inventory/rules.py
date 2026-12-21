from typing import Any

from catalog.models import ActionType, ItemCategory, ItemSize
from catalog.stats import weapon_stats
from core.management_api import StateConflict

from .models import ARMOR, BAG, HANDS, POCKETS, SLOTS, InventoryItem
from .starter import POTION


def playable_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Дополняем старые снимки без обращения к изменяемому каталогу."""
    data = {**snapshot, "allowed_stats": weapon_stats(snapshot)}
    if data.get("category") == ItemCategory.CONSUMABLE:
        data["action_type"] = ActionType.QUICK
        # Уточняем название прежнего базового зелья, сохраняя снимок и названия из каталога.
        if (
            data.get("id") is None and data.get("illustration") == POTION["illustration"]
            and data.get("name") == "Зелье здоровья" and data.get("size") == ItemSize.SMALL
            and data.get("effects") == POTION["effects"]
        ):
            data["name"] = POTION["name"]
    return data


def footprint(entry: InventoryItem, slot: str) -> tuple[str, ...]:
    category = entry.snapshot["category"]
    large = entry.snapshot["size"] == ItemSize.LARGE
    if category == ItemCategory.ACCESSORY:
        raise StateConflict("Аксессуары недоступны.")
    if slot in BAG:
        if large and slot != BAG[0]:
            raise StateConflict("Большой предмет занимает обе ячейки рюкзака.")
        return BAG if large else (slot,)
    if slot in HANDS:
        if category not in (ItemCategory.WEAPON, ItemCategory.SHIELD):
            raise StateConflict("В руки можно взять оружие или щит.")
        return HANDS if large else (slot,)
    if slot in ARMOR:
        if category != ItemCategory.ARMOR:
            raise StateConflict("Здесь можно надеть только броню.")
        return ARMOR if large else (slot,)
    if slot in POCKETS:
        if large:
            raise StateConflict("В карман помещается только маленький предмет.")
        return (slot,)
    raise StateConflict("Такой ячейки нет.")


def free_slot(items: list[InventoryItem], incoming: InventoryItem) -> str | None:
    """Сначала ищем место в рюкзаке, затем в карманах. Экипировку не переставляем."""
    occupied = {cell for entry in items for cell in footprint(entry, entry.slot)}
    for slot in (*BAG, *POCKETS, *HANDS, *ARMOR):
        try:
            target = footprint(incoming, slot)
        except StateConflict:
            continue
        if occupied.isdisjoint(target):
            return slot
    return None


def move_plan(
    items: list[InventoryItem], moving: InventoryItem, slot: str
) -> dict[InventoryItem, str]:
    target = footprint(moving, slot)
    occupied = {
        cell: entry for entry in items if entry != moving for cell in footprint(entry, entry.slot)
    }
    # Большой предмет на двух ячейках переносится только один раз.
    displaced = list(dict.fromkeys(occupied[cell] for cell in target if cell in occupied))
    plan = {moving: slot}
    if not displaced:
        return plan

    released = [cell for cell in footprint(moving, moving.slot) if cell not in target]
    if len(displaced) > len(released):
        raise StateConflict("Сначала освободи место для предмета.")
    if moving.slot in (*BAG, *POCKETS) and displaced[0].snapshot["size"] == ItemSize.LARGE:
        # Кинжал можно достать из любого кармана или ячейки. Луку нужна вся пара рюкзака.
        released = [BAG[0]]
    plan.update(zip(displaced, released))

    taken: set[str] = set()
    for entry in items:
        cells = footprint(entry, plan.get(entry, entry.slot))
        if not taken.isdisjoint(cells):
            raise StateConflict("Для обмена предметами не хватает свободного места.")
        taken.update(cells)
    return plan


def destinations(items: list[InventoryItem], moving: InventoryItem) -> list[str]:
    available = []
    current = footprint(moving, moving.slot)
    for slot in SLOTS:
        if slot in current:
            continue
        try:
            move_plan(items, moving, slot)
        except StateConflict:
            continue
        available.append(slot)
    return available
