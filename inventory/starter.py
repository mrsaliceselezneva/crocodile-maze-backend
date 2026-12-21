from typing import Any

from catalog.models import ActionType, ItemCategory, ItemRarity, ItemSize, ItemTemplate
from catalog.stats import weapon_stats

from .models import Inventory, InventoryItem


def item(
    illustration: str | None, name: str, description: str, category: ItemCategory | str, action: ActionType,
    *, size: ItemSize = ItemSize.SMALL, rarity: ItemRarity = ItemRarity.COMMON,
    damage: int | None = None, defense: int | None = None, effect: tuple[str, int] | None = None,
    mana_cost: int = 0, magic_effect: str = "",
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
        "mana_cost": mana_cost,
        "magic_effect": magic_effect,
        "allowed_stats": weapon_stats({"category": category, "illustration": illustration, "name": name}),
        "defense": defense,
        "effects": [{"code": effect[0], "value": effect[1]}] if effect else [],
        "hands_required": template.hands_required,
        "fits_in_pocket": template.fits_in_pocket,
    }


POTION = item(
    "potion", "Маленькое зелье здоровья", "Настой рябины и целебных трав.",
    ItemCategory.CONSUMABLE, ActionType.QUICK, effect=("health", 2),
)
LARGE_POTION = item(
    POTION["illustration"], "Большое зелье здоровья", "Большой флакон настоя рябины и целебных трав.",
    ItemCategory.CONSUMABLE, ActionType.QUICK, size=ItemSize.LARGE, effect=("health", 5),
)
MANA_POTION = item(
    "mana_potion", "Маленькое зелье маны", "Настой синих васильков.",
    ItemCategory.CONSUMABLE, ActionType.QUICK, effect=("mana", 2),
)
LARGE_MANA_POTION = item(
    "mana_potion", "Большое зелье маны", "Большой флакон настоя синих васильков.",
    ItemCategory.CONSUMABLE, ActionType.QUICK, size=ItemSize.LARGE, effect=("mana", 5),
)
TENT = item(
    "tent", "Походная палатка", "Скрывает от монстров и в полночь восстанавливает всё здоровье. Исчезает при первом шаге.",
    "TENT", ActionType.QUICK, size=ItemSize.LARGE,
)
BOW = item(
    "bow", "Лук", "Двуручный лук из гибкого ясеня.",
    ItemCategory.WEAPON, ActionType.FULL, size=ItemSize.LARGE, damage=2,
)
DAGGER = item(
    "dagger", "Кинжал", "Тонкое лезвие из воронёной стали.",
    ItemCategory.WEAPON, ActionType.QUICK, damage=1,
)
STARTER = (("right_hand", BOW), ("pocket_1", POTION), ("pocket_2", DAGGER))


def starter_items(inventory: Inventory) -> list[InventoryItem]:
    return [
        InventoryItem(inventory=inventory, slot=slot, snapshot=snapshot)
        for slot, snapshot in STARTER
    ]
