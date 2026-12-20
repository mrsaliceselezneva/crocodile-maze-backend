from typing import Any

from catalog.models import ActionType, ItemCategory, ItemRarity, ItemSize, ItemTemplate

from .models import Inventory, InventoryItem


def item(
    illustration: str, name: str, description: str, category: ItemCategory, action: ActionType,
    *, size: ItemSize = ItemSize.SMALL, rarity: ItemRarity = ItemRarity.COMMON,
    damage: int | None = None, defense: int | None = None, effect: tuple[str, int] | None = None,
) -> dict[str, Any]:
    template = ItemTemplate(category=category, size=size)
    return {
        "id": None,
        "illustration": illustration,
        "name": name,
        "description": description,
        "category": category,
        "rarity": rarity,
        "size": size,
        "action_type": action,
        "damage": damage,
        "defense": defense,
        "effects": [{"code": effect[0], "value": effect[1]}] if effect else [],
        "hands_required": template.hands_required,
        "fits_in_pocket": template.fits_in_pocket,
    }


POTION = item(
    "potion", "Зелье здоровья", "Настой рябины и целебных трав.",
    ItemCategory.CONSUMABLE, ActionType.QUICK, effect=("health", 2),
)
STARTER = (
    ("right_hand", item(
        "sword", "Короткий меч", "Клинок стражника у старых ворот.",
        ItemCategory.WEAPON, ActionType.FULL, damage=2,
    )),
    ("left_hand", item(
        "axe", "Топорик", "По рукояти вьётся резной плющ.",
        ItemCategory.WEAPON, ActionType.FULL, damage=3,
    )),
    ("pocket_1", POTION),
    ("pocket_1", POTION),
    ("pocket_2", item(
        "dagger", "Кинжал", "Тонкое лезвие из воронёной стали.",
        ItemCategory.WEAPON, ActionType.QUICK, damage=1,
    )),
    ("bag_1", item(
        "staff", "Двуручный посох", "В навершии мерцает осколок лунного камня.",
        ItemCategory.WEAPON, ActionType.FULL, size=ItemSize.LARGE, rarity=ItemRarity.UNCOMMON, damage=4,
    )),
    ("bag_3", item(
        "armor", "Кожаная броня", "Прочная кожа с медными заклёпками.",
        ItemCategory.ARMOR, ActionType.FULL, size=ItemSize.LARGE, defense=2,
    )),
    ("bag_5", item(
        "ring", "Кольцо удачи", "Изумруд теплеет у тайных дверей.",
        ItemCategory.ACCESSORY, ActionType.QUICK, rarity=ItemRarity.UNCOMMON, effect=("luck", 1),
    )),
)


def starter_items(inventory: Inventory) -> list[InventoryItem]:
    return [
        InventoryItem(inventory=inventory, slot=slot, snapshot=snapshot)
        for slot, snapshot in STARTER
    ]
