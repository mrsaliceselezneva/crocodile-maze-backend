"""Единая стоимость экипировки для каталога, витрины и покупки."""

from .models import ItemCategory, ItemRarity

EQUIPMENT = (ItemCategory.WEAPON, ItemCategory.SHIELD, ItemCategory.ARMOR)
BASE_PRICE = {
    ItemRarity.COMMON: 4,
    ItemRarity.UNCOMMON: 8,
    ItemRarity.RARE: 12,
    ItemRarity.EPIC: 16,
    ItemRarity.LEGENDARY: 20,
}


def equipment_price(rarity: str, damage: int | None, defense: int | None, effects: int) -> int:
    # У оружия задан урон, у щита и брони защита. Первая единица входит в цену.
    strength = damage or defense or 1
    return BASE_PRICE[rarity] + strength - 1 + 2 * effects
