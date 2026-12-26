"""Кованый навсегда получает характеристики двух выбранных экземпляров."""
import re

from django.db import transaction

from catalog.models import ItemCategory
from core.management_api import StateConflict
from inventory.models import InventoryItem
from inventory.services import ensure_weapon, get_items
from users.models import User

from .equipment import DAMAGE_EFFECTS, effect
from .models import Progress

# В каталоге нет подтипов оружия. Опираемся на имя и иллюстрацию сохранённого
# экземпляра, чтобы переименование или удаление шаблона не меняло доступность.
SWORDS = {
    "меч", "клинок", "сабля", "шпага", "рапира", "катана", "ятаган", "палаш", "скимитар",
    "гладиус", "фальшион", "эспадон", "клеймор", "цвайхендер", "шашка",
    "sword", "blade", "sabre", "saber", "rapier", "katana", "cutlass", "scimitar",
    "longsword", "shortsword", "greatsword",
}
OTHER_WEAPONS = {"лук", "арбалет", "посох", "кинжал", "нож", "bow", "crossbow", "staff", "dagger", "knife"}


def _sword(snapshot: dict) -> bool:
    if snapshot["category"] != ItemCategory.WEAPON:
        return False
    words = set(re.findall(r"[^\W_]+", snapshot["name"].casefold()))
    words.add((snapshot.get("illustration") or "").casefold())
    return not words.isdisjoint(SWORDS) and words.isdisjoint(OTHER_WEAPONS)


def _option(item: InventoryItem, stat: str, *bonuses: str) -> dict:
    data = item.snapshot
    power = (data.get(stat) or 0) + effect(data, *bonuses)
    return {"id": item.pk, "name": data["name"], "value": min(2**31 - 1, max(1, power))}


def options(items: list[InventoryItem]) -> dict[str, list[dict]]:
    # Отдать последнее оружие нельзя, даже если у героя остаются боевые свитки.
    spare = sum(row.snapshot["category"] == ItemCategory.WEAPON for row in items) > 1
    return {
        "swords": [_option(row, "damage", *DAMAGE_EFFECTS) for row in items if spare and _sword(row.snapshot)],
        "shields": [_option(row, "defense", "defense") for row in items if row.snapshot["category"] == ItemCategory.SHIELD],
    }


@transaction.atomic
def create(progress: Progress, sword_id: int | None, shield_id: int | None) -> None:
    """Вызов в транзакции хода после проверки карты, подтверждения, маны и свитка."""
    if (type(sword_id) is not int or type(shield_id) is not int or sword_id <= 0 or shield_id <= 0
            or sword_id == shield_id):
        raise StateConflict("Для Кованого выбери меч и щит.")
    User.objects.select_for_update(no_key=True).only("pk").get(pk=progress.student_id)
    items = get_items(progress.student_id)
    selected = {sword_id, shield_id}
    ensure_weapon([item for item in items if item.pk not in selected])
    available = options(items)
    sword = next((item for item in available["swords"] if item["id"] == sword_id), None)
    shield = next((item for item in available["shields"] if item["id"] == shield_id), None)
    if sword is None or shield is None:
        raise StateConflict("Выбранный меч или щит недоступен. Проверь вещи в рюкзаке.")
    # Слияние необратимо. В отличие от вещей скелета и энта, эти предметы
    # нельзя снять, передать напарнику или получить назад после ухода Кованого.
    count, _ = InventoryItem.objects.filter(inventory_id=progress.student_id, pk__in=selected).delete()
    if count != 2:
        raise StateConflict("Состав рюкзака изменился. Выбери предметы заново.")
    progress.forged_attack = sword["value"]
    progress.forged_defense = shield["value"]
