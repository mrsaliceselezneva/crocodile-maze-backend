from itertools import permutations
from typing import Any

from catalog.models import ActionType, ArmorPart, ItemCategory, ItemSize
from catalog.stats import weapon_stats
from core.management_api import StateConflict

from .models import ARMOR, BAG, HANDS, POCKETS, SLOTS, InventoryItem
from .starter import POTION

ARMOR_SLOTS = {ArmorPart.HELMET: ARMOR[2], ArmorPart.BODY: ARMOR[0], ArmorPart.BOOTS: ARMOR[1]}


def playable_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Дополняем старые снимки без обращения к изменяемому каталогу."""
    data = {**snapshot, "allowed_stats": weapon_stats(snapshot)}
    if data.get("category") == ItemCategory.ARMOR:
        data.setdefault("armor_part", "")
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
    if category == "TENT" and (slot not in BAG or not large):
        raise StateConflict("Палатке нужны две соседние ячейки рюкзака.")
    if slot in BAG:
        if not large:
            return (slot,)
        index = BAG.index(slot)
        if index + 1 >= len(BAG):
            raise StateConflict("Большому предмету нужны две соседние ячейки рюкзака.")
        return BAG[index:index + 2]
    if slot in HANDS:
        if category not in (ItemCategory.WEAPON, ItemCategory.SHIELD):
            raise StateConflict("В руки можно взять оружие или щит.")
        return HANDS if large else (slot,)
    if slot in ARMOR:
        if category != ItemCategory.ARMOR:
            raise StateConflict("Здесь можно надеть только броню.")
        part = entry.snapshot.get("armor_part")
        if part and ARMOR_SLOTS.get(part) != slot:
            raise StateConflict("Эта броня надевается в другую ячейку.")
        if large:
            # У прежнего доспеха основная ячейка могла быть любой из первых двух.
            if slot not in ARMOR[:2] or (part and part != ArmorPart.BODY):
                raise StateConflict("Большой доспех занимает ячейки доспеха и ботинок.")
            return ARMOR[:2]
        return (slot,)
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
    if (
        len(displaced) == 1 and (moving.slot in BAG or moving.slot in POCKETS and slot not in BAG)
        and displaced[0].snapshot["size"] == ItemSize.LARGE
    ):
        # Например, при обмене кинжала из кармана на лук подойдёт любая свободная пара рюкзака.
        released = list(BAG[:-1])

    # Вытесненных вещей не больше двух. Проверяем оба порядка, чтобы ботинки и
    # лёгкий доспех из рюкзака при обмене заняли свои ячейки независимо от порядка.
    fixed = {cell for cell, entry in occupied.items() if entry not in displaced}
    for positions in permutations(released, len(displaced)):
        taken = fixed.union(target)
        for entry, destination in zip(displaced, positions):
            try:
                cells = footprint(entry, destination)
            except StateConflict:
                break
            if not taken.isdisjoint(cells):
                break
            taken.update(cells)
        else:
            plan.update(zip(displaced, positions))
            return plan
    raise StateConflict("Для обмена предметами не хватает свободного места.")


def destinations(items: list[InventoryItem], moving: InventoryItem) -> list[str]:
    available = []
    current = footprint(moving, moving.slot)
    for slot in SLOTS:
        try:
            if footprint(moving, slot) == current:
                continue
            move_plan(items, moving, slot)
        except StateConflict:
            continue
        available.append(slot)
    return available
