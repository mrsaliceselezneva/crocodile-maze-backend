"""Единая стоимость экипировки для каталога, витрины и покупки."""

from .models import ItemCategory, ItemRarity, ItemTemplate, MagicEffect

EQUIPMENT = (ItemCategory.WEAPON, ItemCategory.SHIELD, ItemCategory.ARMOR)
MERCHANDISE = (*EQUIPMENT, ItemCategory.SPELL)
GUIDANCE_PRICE = 150
BASE_PRICE = {
    ItemRarity.COMMON: 4,
    ItemRarity.UNCOMMON: 8,
    ItemRarity.RARE: 12,
    ItemRarity.EPIC: 16,
    ItemRarity.LEGENDARY: 20,
}


def equipment_price(
    rarity: str, damage: int | None, defense: int | None, effects: int,
    magic_effect: str = "", mana_cost: int = 0,
) -> int:
    if magic_effect == MagicEffect.GUIDANCE:
        # Та же цена определяет малый вес свитка при розыгрыше витрины.
        return GUIDANCE_PRICE
    # Первые единицы силы и расхода маны входят в цену. Чем дороже применение,
    # тем меньше надбавка к базовой стоимости редкости.
    strength = damage or defense or 1
    surcharge = strength - 1 + 2 * (effects + bool(magic_effect)) - max(0, mana_cost - 1)
    return BASE_PRICE[rarity] + max(0, surcharge)


def equipment_weight(price: int) -> float:
    return 1 / price


def safe_chest_odds(item: ItemTemplate | None) -> int:
    """Шанс получить оружие без боя в сотых долях процента. Базовые 5% при цене 4."""
    if not item or item.category != ItemCategory.WEAPON or not item.is_active or item.is_archived:
        return 0
    price = equipment_price(
        item.rarity, item.damage, item.defense, item.effects.count(), item.magic_effect, item.mana_cost,
    )
    return max(1, 500 * BASE_PRICE[ItemRarity.COMMON] // price)


def mimic_chance(item: ItemTemplate | None, *, effect_count: int | None = None) -> int:
    """Цена простейшего оружия даёт 100 %. Набор других товаров на шанс не влияет."""
    if not item or item.category != ItemCategory.WEAPON or not item.is_active or item.is_archived:
        return 0
    if effect_count is None:
        effect_count = item.effects.count()
    price = equipment_price(item.rarity, item.damage, item.defense, effect_count, item.magic_effect, item.mana_cost)
    percent = 100 * BASE_PRICE[ItemRarity.COMMON] * equipment_weight(price)
    return min(100, max(1, int(percent + 0.5)))
