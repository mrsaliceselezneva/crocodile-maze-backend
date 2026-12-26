"""Вещи спутника отделены от доступных для боя, торговли и расходования вещей героя."""
from datetime import datetime

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound

from catalog.models import ItemCategory, MagicEffect
from catalog.stats import weapon_stats
from core.management_api import StateConflict
from expeditions.models import Progress
from expeditions.progress import CompanionKind
from users.models import User

from .models import COMPANION_BAG, HANDS, CompanionItem, InventoryItem
from .rules import footprint, free_slot
from .services import active_runs, ensure_weapon, get_inventory, in_combat, player_bag_slots
from .trade import NO_SPACE, active_loot

OPERATIONS = ("EQUIP", "PACK", "TAKE")
WITH_BAG = (CompanionKind.SKELETON, CompanionKind.ENT)
MAGIC_BONUSES = {*MagicEffect.values, "MANA", "COLD_DAMAGE", "FIRE_DAMAGE", "POISON_DAMAGE", "MAGIC", "MAGIC_DAMAGE"}


def active_companion(student_id: int, now: datetime) -> Progress | None:
    return active_runs(student_id, now).exclude(companion="").first()


def has_items(student_id: int) -> bool:
    return CompanionItem.objects.filter(inventory_id=student_id).exists()


def equipped(student_id: int) -> list[CompanionItem]:
    return list(CompanionItem.objects.filter(inventory_id=student_id, slot__in=HANDS))


def _magical(data: dict) -> bool:
    if data.get("magic_effect") or data.get("mana_cost") or "intellect" in weapon_stats(data):
        return True
    # Старые шаблоны могут хранить огонь, яд и другие чары в списке бонусов.
    return any(effect["code"].upper().replace("-", "_") in MAGIC_BONUSES for effect in data.get("effects", []))


def _give_slot(
    kind: str, items: list[InventoryItem], carried: list[CompanionItem], entry: InventoryItem, operation: str,
) -> str:
    if kind not in WITH_BAG:
        raise StateConflict("У тебя нет компаньона с рюкзаком.")
    data = entry.snapshot
    category = data["category"]
    if category == ItemCategory.SPELL:
        raise StateConflict("Свитки хранятся только в книге заклинаний.")
    if kind == "SKELETON" and _magical(data):
        raise StateConflict("Скелету нельзя передавать магические предметы.")
    if category == ItemCategory.WEAPON:
        ensure_weapon([other for other in items if other != entry])

    slots = COMPANION_BAG
    if operation == "EQUIP":
        if kind != "SKELETON" or category not in (ItemCategory.WEAPON, ItemCategory.SHIELD):
            raise StateConflict("Только скелет может взять в руки оружие или щит.")
        if any(other.slot in HANDS and other.snapshot["category"] == category for other in carried):
            raise StateConflict("Скелету можно дать в руки одно оружие и один щит.")
        slots = HANDS
    occupied = {cell for other in carried for cell in footprint(other, other.slot, len(COMPANION_BAG))}
    for slot in slots:
        if slot in occupied:
            continue
        cells = footprint(entry, slot, len(COMPANION_BAG))
        if occupied.isdisjoint(cells):
            return slot
    raise StateConflict("Сначала освободи место у компаньона.")


def companion_state(student_id: int, items: list[InventoryItem], capacity: int, in_battle: bool) -> dict | None:
    now = timezone.now()
    current = active_companion(student_id, now)
    carried = list(CompanionItem.objects.filter(inventory_id=student_id))
    if not current and not carried:
        return None
    kind = current.companion if current else ""
    pending = active_loot(student_id, now).exists()
    state = {"kind": kind, "items": carried, "pending_loot": pending, "equip": [], "pack": [], "take": []}
    if not in_battle and not pending:
        if kind in WITH_BAG:
            for entry in items:
                for operation in ("EQUIP", "PACK"):
                    try:
                        _give_slot(kind, items, carried, entry, operation)
                    except StateConflict:
                        continue
                    state[operation.lower()].append(entry.pk)
        state["take"] = [entry.pk for entry in carried if free_slot(items, entry, capacity)]
    return state


@transaction.atomic
def transfer(student_id: int, item_id: int, operation: str) -> list[InventoryItem]:
    # Как для хода и выбрасывания, сначала блокируем игрока, затем инвентарь.
    User.objects.select_for_update(no_key=True).only("pk").get(pk=student_id)
    now = timezone.now()
    if in_combat(student_id):
        raise StateConflict("Обмен с компаньоном доступен только вне боя.")
    if active_loot(student_id, now).exists():
        raise StateConflict("Сначала реши, что делать с добычей в лабиринте.")
    inventory, items = get_inventory(student_id)
    carried = list(inventory.companion_items.all())
    if operation == "TAKE":
        # Вернуть свои предметы можно, даже если карта закрылась или спутник исчез.
        source = next((entry for entry in carried if entry.pk == item_id), None)
        if not source:
            raise NotFound("У компаньона нет этого предмета.")
        destination = free_slot(items, source, player_bag_slots(student_id))
        if not destination:
            raise StateConflict(NO_SPACE)
        items.append(inventory.items.create(slot=destination, snapshot=source.snapshot, image=source.image.name))
    elif operation in ("EQUIP", "PACK"):
        source = next((entry for entry in items if entry.pk == item_id), None)
        if not source:
            raise NotFound("Предмет не найден в твоём рюкзаке.")
        current = active_companion(student_id, now)
        destination = _give_slot(current.companion if current else "", items, carried, source, operation)
        inventory.companion_items.create(slot=destination, snapshot=source.snapshot, image=source.image.name)
        items.remove(source)
    else:
        raise StateConflict("Неизвестная операция обмена.")
    source.delete()
    return items
