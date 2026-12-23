"""Один расчёт для показанных шансов и для проверки боевого приёма."""

from catalog.models import ItemSize, MonsterTemplate
from inventory.models import ARMOR, HANDS, InventoryItem
from inventory.rules import is_bag

from . import magic


def load(items: list[InventoryItem]) -> tuple[int, int]:
    worn = packed = 0
    for item in items:
        if item.snapshot.get("size") != ItemSize.LARGE:
            continue
        # Один предмет может занимать две руки или две ячейки рюкзака.
        if item.slot in HANDS or item.slot in ARMOR:
            worn += 1
        elif is_bag(item.slot):
            packed += 1
    return worn, packed


def _bonus(difference: int) -> int:
    gap = min(15, abs(difference))
    points = 5 * min(gap, 5) + max(0, gap - 5)
    return points if difference >= 0 else -points


def _chance(value: int) -> int:
    return max(5, min(95, value))


def options(player: dict, monster: MonsterTemplate, battle: dict) -> dict:
    effects = battle.get("enemy_effects", [])
    strength = magic.adjusted("strength", monster.strength, effects)
    dexterity = magic.adjusted("dexterity", monster.dexterity, effects)
    dodge = _bonus(player["dexterity"] - dexterity)
    defend = _bonus(player["strength"] - strength)
    flee = _bonus(player["intellect"] - strength)
    worn, packed = player["load"]
    dodge_penalty = 5 * worn + 2 * packed
    flee_penalty = 5 * worn + 3 * packed
    return {
        "dodge_chance": _chance(65 + dodge - dodge_penalty),
        "dodge_reduction": min(6, 2 + player["dexterity"] // 5),
        "defend_chance": _chance(60 + defend),
        "defense_bonus": min(7, 3 + player["strength"] // 5),
        "flee_chance": _chance(40 + flee - flee_penalty),
        "maneuvers": {
            "worn": worn, "packed": packed, "dodge_bonus": dodge, "defend_bonus": defend,
            "flee_bonus": flee, "dodge_penalty": dodge_penalty, "flee_penalty": flee_penalty,
        },
    }
