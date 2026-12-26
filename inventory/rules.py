import re
from collections.abc import Iterator
from itertools import chain, permutations
from typing import Any

from catalog.models import SUMMONS, SUMMON_COST, ActionType, ArmorPart, ItemCategory, ItemSize
from catalog.stats import weapon_stats
from core.management_api import StateConflict

from .models import ARMOR, BAG, BAG_PATTERN, HANDS, POCKETS, SPELLBOOK, CompanionItem, InventoryItem
from .starter import POTION

ARMOR_SLOTS = {ArmorPart.HELMET: ARMOR[2], ArmorPart.BODY: ARMOR[0], ArmorPart.BOOTS: ARMOR[1]}
EXPLICIT_BAG_SLOTS = 100


def bag_capacity(strength: int) -> int:
    """Герой получает ячейки только за полные десятки постоянной силы."""
    return len(BAG) + strength // 10


def is_bag(slot: str) -> bool:
    return re.fullmatch(BAG_PATTERN, slot) is not None


def _bag_cells(count: int) -> Iterator[str]:
    return (f"bag_{index}" for index in range(1, count + 1))


def playable_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    """Дополняем старые снимки без обращения к изменяемому каталогу."""
    data = {"magic_effect": "", "mana_cost": 0, **snapshot, "allowed_stats": weapon_stats(snapshot)}
    if data["magic_effect"] in SUMMONS:
        data["mana_cost"] = 0 if data["magic_effect"] == "FORGED" else SUMMON_COST
        if data.get("description") == "У останков отдай 1 здоровье за союзника. До трёх раз он нанесёт 2 урона за 1 здоровье.":
            data["description"] = "Подними у останков. Теряешь 1 HP за призыв, каждый день, вход в бой и действие скелета."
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


def footprint(entry: InventoryItem | CompanionItem, slot: str, bag_slots: int = len(BAG)) -> tuple[str, ...]:
    category = entry.snapshot["category"]
    large = entry.snapshot["size"] == ItemSize.LARGE
    if category == ItemCategory.ACCESSORY:
        raise StateConflict("Аксессуары недоступны.")
    if category == ItemCategory.SPELL or slot in SPELLBOOK:
        if category != ItemCategory.SPELL or slot not in SPELLBOOK:
            raise StateConflict("Свитки хранятся отдельно в книге заклинаний.")
        if not large:
            return (slot,)
        index = SPELLBOOK.index(slot)
        if index + 1 >= len(SPELLBOOK):
            raise StateConflict("Большому свитку нужны две соседние ячейки книги.")
        return SPELLBOOK[index:index + 2]
    if category == "TENT" and (not is_bag(slot) or not large):
        raise StateConflict("Палатке нужны две соседние ячейки рюкзака.")
    if is_bag(slot):
        index = int(slot[4:])
        if index > bag_slots:
            raise StateConflict("Эта ячейка рюкзака ещё не открыта.")
        if not large:
            return (slot,)
        if index == bag_slots:
            raise StateConflict("Большому предмету нужны две соседние ячейки рюкзака.")
        return slot, f"bag_{index + 1}"
    if slot in HANDS:
        if category not in (ItemCategory.WEAPON, ItemCategory.SHIELD):
            raise StateConflict("В руки можно взять оружие или щит.")
        return HANDS if large else (slot,)
    if slot in ARMOR:
        if category != ItemCategory.ARMOR:
            raise StateConflict("Здесь можно надеть только броню.")
        part = entry.snapshot.get("armor_part")
        if large:
            if part and (part != ArmorPart.BODY or slot == ARMOR[1]):
                raise StateConflict("Большой доспех занимает место для доспеха и для ботинок или шлема.")
            # Первые два старых слота по-прежнему обозначают одну и ту же пару.
            return (ARMOR[0], ARMOR[2]) if slot == ARMOR[2] else ARMOR[:2]
        if part and ARMOR_SLOTS.get(part) != slot:
            raise StateConflict("Эта броня надевается в другую ячейку.")
        return (slot,)
    if slot in POCKETS:
        if large:
            raise StateConflict("В карман помещается только маленький предмет.")
        return (slot,)
    raise StateConflict("Такой ячейки нет.")


def free_slot(items: list[InventoryItem], incoming: InventoryItem | CompanionItem, bag_slots: int = len(BAG)) -> str | None:
    """Сначала ищем место в рюкзаке, затем в карманах. Экипировку не переставляем."""
    occupied = {cell for entry in items for cell in footprint(entry, entry.slot, bag_slots)}
    slots = SPELLBOOK if incoming.snapshot["category"] == ItemCategory.SPELL else chain(
        _bag_cells(bag_slots), POCKETS, HANDS, ARMOR,
    )
    for slot in slots:
        try:
            target = footprint(incoming, slot, bag_slots)
        except StateConflict:
            continue
        if occupied.isdisjoint(target):
            return slot
    return None


def _shift_armor(
    items: list[InventoryItem], incoming: InventoryItem, slot: str,
) -> dict[InventoryItem, str]:
    """Освободить место для ботинок или шлема, оставив большой доспех надетым."""
    if slot not in ARMOR[1:] or incoming.snapshot.get("armor_part") not in (ArmorPart.BOOTS, ArmorPart.HELMET):
        return {}
    equipped = {
        cell: entry for entry in items if entry != incoming and entry.slot in ARMOR
        for cell in footprint(entry, entry.slot)
    }
    heavy = equipped.get(slot)
    if not heavy or heavy != equipped.get(ARMOR[0]):
        return {}
    alternate = ARMOR[2] if slot == ARMOR[1] else ARMOR[1]
    plan = {heavy: ARMOR[2] if alternate == ARMOR[2] else ARMOR[0]}
    if other := equipped.get(alternate):
        # Вручную можно поменять ботинки на шлем. При выдаче новой вещи
        # исходной ячейки нет, поэтому ничего из надетого не вытесняем.
        if not is_bag(incoming.slot) and incoming.slot not in POCKETS:
            return {}
        plan[other] = incoming.slot
    return plan


def automatic_placement(
    items: list[InventoryItem], incoming: InventoryItem, bag_slots: int,
) -> tuple[str | None, dict[InventoryItem, str]]:
    slot = free_slot(items, incoming, bag_slots)
    if not slot and (target := ARMOR_SLOTS.get(incoming.snapshot.get("armor_part"))):
        if shift := _shift_armor(items, incoming, target):
            return target, shift
    return slot, {}


def move_plan(
    items: list[InventoryItem], moving: InventoryItem, slot: str, bag_slots: int,
) -> dict[InventoryItem, str]:
    target = footprint(moving, slot, bag_slots)
    occupied = {
        cell: entry for entry in items if entry != moving for cell in footprint(entry, entry.slot, bag_slots)
    }
    # Большой предмет на двух ячейках переносится только один раз.
    displaced = list(dict.fromkeys(occupied[cell] for cell in target if cell in occupied))
    plan = {moving: slot}
    if not displaced:
        return plan
    if shift := _shift_armor(items, moving, slot):
        return {**plan, **shift}

    released = [cell for cell in footprint(moving, moving.slot, bag_slots) if cell not in target]
    if len(displaced) > len(released):
        raise StateConflict("Сначала освободи место для предмета.")
    candidates = permutations(released, len(displaced))
    if len(displaced) == 1 and displaced[0].snapshot["size"] == ItemSize.LARGE:
        if moving.slot in SPELLBOOK:
            candidates = ((cell,) for cell in SPELLBOOK[:-1])
        elif is_bag(moving.slot) or moving.slot in POCKETS and not is_bag(slot):
            # Например, при обмене кинжала из кармана на лук подойдёт любая свободная пара рюкзака.
            candidates = ((cell,) for cell in _bag_cells(bag_slots - 1))

    # Вытесненных вещей не больше двух. Проверяем оба порядка, чтобы ботинки и
    # лёгкий доспех из рюкзака при обмене заняли свои ячейки независимо от порядка.
    fixed = {cell for cell, entry in occupied.items() if entry not in displaced}
    for positions in candidates:
        taken = fixed.union(target)
        for entry, destination in zip(displaced, positions):
            try:
                cells = footprint(entry, destination, bag_slots)
            except StateConflict:
                break
            if not taken.isdisjoint(cells):
                break
            taken.update(cells)
        else:
            plan.update(zip(displaced, positions))
            return plan
    raise StateConflict("Для обмена предметами не хватает свободного места.")


def _extra_bag_destinations(
    items: list[InventoryItem], moving: InventoryItem, bag_slots: int,
) -> tuple[list[str], list[tuple[int, int]]]:
    # У очень сильного героя пустые участки передаём диапазонами, без списка из миллионов строк.
    # Любое место, задевающее текущие вещи, проверяем обычным планом обмена.
    first = EXPLICIT_BAG_SLOTS + 1
    if bag_slots < first or moving.snapshot["category"] == ItemCategory.SPELL:
        return [], []
    large = moving.snapshot["size"] == ItemSize.LARGE
    last = bag_slots - int(large)
    occupied = {
        int(cell[4:]) for entry in items if is_bag(entry.slot)
        for cell in footprint(entry, entry.slot, bag_slots)
    }
    if large:
        occupied |= {index - 1 for index in occupied}
    check, ranges = [], []
    for index in sorted(i for i in occupied if first <= i <= last):
        check.append(f"bag_{index}")
        if first < index:
            ranges.append((first, index - 1))
        first = index + 1
    if first <= last:
        ranges.append((first, last))
    return check, ranges


def destinations(
    items: list[InventoryItem], moving: InventoryItem, bag_slots: int,
) -> tuple[list[str], list[tuple[int, int]]]:
    available = []
    current = footprint(moving, moving.slot, bag_slots)
    cells = _bag_cells(min(bag_slots, EXPLICIT_BAG_SLOTS))
    check, ranges = _extra_bag_destinations(items, moving, bag_slots)
    for slot in chain(HANDS, POCKETS, cells, check, ARMOR, SPELLBOOK):
        try:
            if footprint(moving, slot, bag_slots) == current:
                continue
            move_plan(items, moving, slot, bag_slots)
        except StateConflict:
            continue
        available.append(slot)
    return available, ranges
