"""Шанс манёвра на карточке и при броске рассчитывается одинаково."""

from catalog.models import ItemSize, MonsterTemplate
from inventory.models import ARMOR, HANDS, InventoryItem
from inventory.rules import is_bag

from . import magic


def load(items: list[InventoryItem]) -> tuple[int, int]:
    # Двуручное оружие или большой доспех — один экземпляр, а не две ячейки.
    worn = packed = 0
    for entry in items:
        if entry.snapshot.get("size") != ItemSize.LARGE:
            continue
        if entry.slot in HANDS or entry.slot in ARMOR:
            worn += 1
        elif is_bag(entry.slot):
            packed += 1
    return worn, packed


def maneuvers(player: dict, monster: MonsterTemplate, battle: dict) -> dict:
    enemy = magic.adjusted("dexterity", monster.dexterity, battle.get("enemy_effects", []))
    difference = player["dexterity"] - enemy
    # Первые пять единиц разницы решают больше, чем дальнейшая раскачка.
    gap = min(15, abs(difference))
    bonus = (5 * min(gap, 5) + max(0, gap - 5)) * (1 if difference >= 0 else -1)
    worn, packed = player["load"]
    dodge_penalty = 5 * worn + 2 * packed
    flee_penalty = 5 * worn + 3 * packed
    return {
        "dodge_chance": max(5, min(95, 65 + bonus - dodge_penalty)),
        "flee_chance": max(5, min(95, 40 + bonus - flee_penalty)),
        "mobility": {
            "worn": worn, "packed": packed, "agility_bonus": bonus,
            "dodge_penalty": dodge_penalty, "flee_penalty": flee_penalty,
        },
    }
