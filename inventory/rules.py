from catalog.models import ItemCategory, ItemSize
from core.management_api import StateConflict

from .models import BAG, HANDS, POCKETS, SLOTS, InventoryItem


def footprint(entry: InventoryItem, slot: str) -> tuple[str, ...]:
    item = entry.snapshot
    category = item["category"]
    if slot in BAG:
        start = BAG.index(slot)
        width = 2 if item["size"] == ItemSize.LARGE else 1
        if start + width > len(BAG):
            raise StateConflict("Большому предмету нужны две соседние ячейки.")
        return BAG[start : start + width]
    if slot in HANDS:
        if category != ItemCategory.WEAPON:
            raise StateConflict("В руки можно взять только оружие.")
        if item["hands_required"] == 2:
            return HANDS
    elif slot in POCKETS:
        if not item["fits_in_pocket"]:
            raise StateConflict("В карман помещаются только маленькие предметы.")
    elif slot == "armor" and category != ItemCategory.ARMOR:
        raise StateConflict("Здесь можно надеть только броню.")
    elif slot == "accessory" and category != ItemCategory.ACCESSORY:
        raise StateConflict("Здесь можно надеть только аксессуар.")
    return (slot,)


def share_pocket(slot: str, entries: list[InventoryItem]) -> bool:
    return slot in POCKETS and len(entries) == 2 and all(
        entry.snapshot["category"] == ItemCategory.CONSUMABLE for entry in entries
    )


def free_slot(items: list[InventoryItem], incoming: InventoryItem) -> str | None:
    """Сначала ищем место в рюкзаке. Уже надетые вещи не переставляем."""
    occupied: dict[str, list[InventoryItem]] = {}
    for entry in items:
        for cell in footprint(entry, entry.slot):
            occupied.setdefault(cell, []).append(entry)
    for slot in (*BAG, *POCKETS, *HANDS, "armor", "accessory"):
        try:
            target = footprint(incoming, slot)
        except StateConflict:
            continue
        if all(
            cell not in occupied or share_pocket(cell, [incoming, *occupied[cell]])
            for cell in target
        ):
            return slot
    return None


def store_two_handed(occupied: set[str], preferred: str) -> str:
    candidates = [cell for cell, adjacent in zip(BAG, BAG[1:]) if not {cell, adjacent} & occupied]
    if not candidates:
        raise StateConflict("Освободи две соседние ячейки для двуручного оружия.")
    return preferred if preferred in candidates else candidates[0]


def move_plan(
    items: list[InventoryItem], moving: InventoryItem, slot: str
) -> dict[InventoryItem, str]:
    target = footprint(moving, slot)
    occupied = {entry: footprint(entry, entry.slot) for entry in items if entry != moving}
    # Один крупный предмет может пересекать обе целевые ячейки.
    displaced = list(
        dict.fromkeys(entry for cell in target for entry, cells in occupied.items() if cell in cells)
    )
    plan = {moving: slot}
    if not displaced or share_pocket(slot, [moving, *displaced]):
        return plan

    if (
        slot in HANDS
        and moving.snapshot["hands_required"] == 1
        and displaced[0].snapshot["hands_required"] == 2
    ):
        taken = {cell for cells in occupied.values() for cell in cells}
        plan[displaced[0]] = store_two_handed(taken, moving.slot)
        return plan

    # При обмене двуручного оружия на два одноручных освобождаются сразу две позиции.
    released = [cell for cell in footprint(moving, moving.slot) if cell not in target]
    if len(displaced) > len(released):
        raise StateConflict("Сначала освободи место для предмета.")
    plan.update(zip(displaced, released))

    layout: dict[str, list[InventoryItem]] = {}
    for entry in items:
        for cell in footprint(entry, plan.get(entry, entry.slot)):
            occupants = layout.setdefault(cell, [])
            occupants.append(entry)
            if len(occupants) > 1 and not share_pocket(cell, occupants):
                raise StateConflict("Для обмена предметами не хватает свободного места.")
    return plan


def destinations(items: list[InventoryItem], moving: InventoryItem) -> list[str]:
    available = []
    for slot in SLOTS:
        if slot == moving.slot or (
            slot in HANDS and moving.slot in HANDS and moving.snapshot["hands_required"] == 2
        ):
            continue
        try:
            move_plan(items, moving, slot)
        except StateConflict:
            continue
        available.append(slot)
    return available
