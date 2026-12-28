from datetime import datetime, time, timedelta
from pathlib import Path
from random import choice, choices
from typing import Any
from uuid import uuid4

from django.db import transaction
from django.db.models import Count, F, OuterRef, Q, QuerySet

from catalog.models import ItemCategory, ItemTemplate, MonsterReward, MonsterRewardShare
from catalog.pricing import EQUIPMENT, MERCHANDISE, equipment_price, equipment_weight
from config.game_time import GAME_ZONE
from core.management_api import StateConflict
from expeditions.models import Assignment, DailyShop, Membership, Progress

from .models import Inventory, InventoryItem, PendingLoot
from .rules import automatic_placement, playable_snapshot
from .services import active_runs, ensure_weapon, get_inventory, player_bag_slots
from .starter import LARGE_MANA_POTION, LARGE_POTION, MANA_POTION, POTION, TENT

# Неположительные номера существуют только на витрине. После покупки у каждой
# вещи будет собственный положительный ID экземпляра в инвентаре.
TENT_ID = -5
POTIONS = {0: POTION, -4: LARGE_POTION}
MANA_POTIONS = {-6: MANA_POTION, -7: LARGE_MANA_POTION}
BASIC_GOODS = {**POTIONS, **MANA_POTIONS, TENT_ID: TENT}
BASIC_PRICES = {0: 4, -4: 8, -6: 4, -7: 8, TENT_ID: 10}
OFFER_FIELDS = (
    "name", "category", "rarity", "size", "description", "damage", "defense", "action_type",
    "allowed_stats", "magic_effect", "mana_cost",
)
NO_SPACE = "Освободи место в рюкзаке. Большому предмету нужны две соседние ячейки."
NO_BOOK_SPACE = "Освободи место в книге заклинаний. Большому свитку нужны две соседние ячейки."


def _snapshot(template: ItemTemplate) -> dict[str, Any]:
    return {
        "id": template.pk,
        "illustration": None,
        **{key: getattr(template, key) for key in OFFER_FIELDS},
        "armor_part": template.armor_part,
        "effects": [{"code": effect.code, "value": effect.value} for effect in template.effects.all()],
        "hands_required": template.hands_required,
        "fits_in_pocket": template.fits_in_pocket,
    }


def _price(item_id: int, snapshot: dict[str, Any]) -> int:
    if item_id in BASIC_PRICES:
        return BASIC_PRICES[item_id]
    return equipment_price(
        snapshot["rarity"], snapshot["damage"], snapshot["defense"], len(snapshot["effects"]),
        snapshot["magic_effect"], snapshot["mana_cost"],
    )


def _offer(item_id: int, snapshot: dict[str, Any], *, has_image: bool = False, loot: bool = False) -> dict[str, Any]:
    snapshot = playable_snapshot(snapshot)
    return {
        "id": item_id,
        "slot": "",
        "price": 0 if loot else _price(item_id, snapshot),
        "illustration": snapshot.get("illustration"),
        "has_image": has_image,
        "armor_part": snapshot.get("armor_part", ""),
        **{key: snapshot[key] for key in (*OFFER_FIELDS, "effects")},
    }


def wallet(user_id: int) -> dict[str, Any]:
    coins = Inventory.objects.filter(pk=user_id).values_list("coins", flat=True).first()
    return {"coins": coins or 0}


def active_loot(user_id: int | OuterRef, now: datetime) -> QuerySet[PendingLoot]:
    # В группе сохраняем привязку к членству на момент победы. В личной игре
    # владельца проверяет active_runs, записи об участии в группе нет.
    return PendingLoot.objects.filter(
        Q(membership__student_id=F("inventory_id"))
        | Q(membership__isnull=True, progress__assignment__private_owner_id=F("inventory_id")),
        inventory_id=user_id,
        progress__in=active_runs(OuterRef("inventory_id"), now),
    ).exclude(snapshot__category=ItemCategory.ACCESSORY)


def loot_offer(loot: PendingLoot) -> dict[str, Any]:
    return _offer(loot.pk, loot.snapshot, has_image=bool(loot.image), loot=True)


def _place(items: list[InventoryItem], incoming: InventoryItem) -> bool:
    """Применяется под блокировкой инвентаря в общей транзакции выдачи."""
    slot, shifts = automatic_placement(items, incoming, player_bag_slots(incoming.inventory_id))
    if not slot:
        return False
    incoming.slot = slot
    for entry, destination in shifts.items():
        entry.slot = destination
        entry.save(update_fields=["slot"])
    return True


@transaction.atomic
def resolve_loot(
    user_id: int, loot: PendingLoot, action: str, discard_ids: list[int],
) -> str:
    """Вызывается после проверки карты, версии и блокировки ученика в play()."""
    if loot.inventory_id != user_id or not loot.progress_id:
        raise StateConflict("Выбор добычи недоступен.")
    name = loot.snapshot["name"]
    if action == "LEAVE" and not discard_ids:
        loot.delete()
        return f"Предмет «{name}» оставлен в лабиринте."
    if action != "TAKE" or len(discard_ids) > 2 or len(set(discard_ids)) != len(discard_ids):
        raise StateConflict("Проверь выбранные предметы.")
    inventory, items = get_inventory(user_id)
    removed = [item for item in items if item.pk in discard_ids]
    if len(removed) != len(discard_ids):
        raise StateConflict("Выбранных предметов уже нет. Обнови инвентарь.")
    spell = loot.snapshot["category"] == ItemCategory.SPELL
    if any((item.snapshot["category"] == ItemCategory.SPELL) != spell for item in removed):
        raise StateConflict("Книга заклинаний и остальной инвентарь занимают разные ячейки.")
    kept = [item for item in items if item.pk not in discard_ids]
    incoming = InventoryItem(
        inventory=inventory, snapshot=playable_snapshot(loot.snapshot), image=loot.image.name,
    )
    if not _place(kept, incoming):
        raise StateConflict(NO_BOOK_SPACE if spell else NO_SPACE)
    if any(item.snapshot["category"] == ItemCategory.WEAPON for item in removed):
        ensure_weapon([*kept, incoming])
    # Сначала проверяем всю раскладку. До этого момента ни одна вещь не удаляется.
    if removed:
        inventory.items.filter(pk__in=discard_ids).delete()
    incoming.save()
    loot.delete()
    return f"Получено «{name}»."


def _stock() -> QuerySet[ItemTemplate]:
    return ItemTemplate.objects.filter(
        pk__gt=0, is_active=True, is_archived=False,
        category__in=MERCHANDISE,
    )


def _draw_equipment(count: int, *, spells: bool = False) -> list[int]:
    # Каждый слот разыгрывается заново из всего каталога, с возвращением.
    # Относительный вес обратно пропорционален цене.
    candidates = _stock().filter(category__in=(ItemCategory.SPELL,) if spells else EQUIPMENT).values_list(
        "pk", "rarity", "damage", "defense", "magic_effect", "mana_cost",
    ).annotate(Count("effects"))
    ids, weights = [], []
    for pk, rarity, damage, defense, magic_effect, mana_cost, effects in candidates:
        ids.append(pk)
        weights.append(equipment_weight(equipment_price(rarity, damage, defense, effects, magic_effect, mana_cost)))
    return choices(ids, weights=weights, k=count) if ids else []


def _draw_magic() -> list[dict[str, int]]:
    return [
        {"id": choice(tuple(MANA_POTIONS)), "remaining": 2},
        *({"id": pk, "remaining": 1} for pk in _draw_equipment(1, spells=True)),
    ]


def _draw() -> list[dict[str, int]]:
    potion = choice(tuple(POTIONS))
    return [
        {"id": potion, "remaining": 2},
        *({"id": pk, "remaining": 1} for pk in _draw_equipment(3)),
        *_draw_magic(),
        {"id": TENT_ID, "remaining": 1},
    ]


def _legacy_slots(shop: DailyShop) -> list[dict[str, int]]:
    # В уже открытых магазинах старой версии могли остаться стартовые вещи.
    return [row for row in shop.offers if row["id"] in (-1, -2, -3)]


def _missing_tent(shop: DailyShop) -> bool:
    return all(row["id"] != TENT_ID for row in shop.offers)


def _missing_mana(shop: DailyShop) -> bool:
    return all(row["id"] not in MANA_POTIONS for row in shop.offers)


def _shops(progress: Progress) -> QuerySet[DailyShop]:
    return DailyShop.objects.filter(assignment_id=progress.assignment_id, position=progress.position)


@transaction.atomic
def merchant(progress: Progress, now: datetime) -> dict[str, Any]:
    day = now.astimezone(GAME_ZONE).date()
    shop = _shops(progress).filter(day=day).first()
    if shop is None or _legacy_slots(shop) or _missing_tent(shop) or _missing_mana(shop):
        # Вход и первое чтение в новый день могут совпасть. Блокируем в том же
        # порядке, что и при покупке, и заново проверяем дату под блокировкой.
        Assignment.objects.select_for_update().only("pk").get(pk=progress.assignment_id)
        shop, _ = DailyShop.objects.select_for_update().get_or_create(
            assignment_id=progress.assignment_id, position=progress.position,
            defaults={"day": day, "offers": _draw},
        )
        if shop.day < day:
            shop.day, shop.offers = day, _draw()
            shop.save(update_fields=["day", "offers"])
        elif stale := _legacy_slots(shop):
            # Сохраняем купленные позиции и остаток зелий. При пустом каталоге
            # убираем только прежние подстановки, откладываем новый выбор до полуночи.
            for row, pk in zip(stale, _draw_equipment(len(stale))):
                row["id"] = pk
            shop.offers = [row for row in shop.offers if row["id"] >= 0 or row["id"] in BASIC_GOODS]
            shop.save(update_fields=["offers"])

        # Дополняем старые витрины в конце, сохраняя индексы и остатки покупок.
        if _missing_mana(shop) or _missing_tent(shop):
            if _missing_mana(shop):
                shop.offers.extend(_draw_magic())
            if _missing_tent(shop):
                shop.offers.append({"id": TENT_ID, "remaining": 1})
            shop.save(update_fields=["offers"])

    ids = [row["id"] for row in shop.offers if row["id"] > 0]
    templates = _stock().prefetch_related("effects").in_bulk(ids)
    buy = []
    for index, row in enumerate(shop.offers):
        pk = row["id"]
        if pk in BASIC_GOODS:
            offer = _offer(pk, BASIC_GOODS[pk])
        elif pk in templates:
            template = templates[pk]
            offer = _offer(pk, _snapshot(template), has_image=bool(template.image))
        else:
            # Архивирование не даёт нового розыгрыша до следующей полуночи.
            continue
        buy.append({**offer, "offer_index": index, "remaining": row["remaining"]})
    return {
        "buy": buy,
        "resets_at": datetime.combine(shop.day + timedelta(days=1), time.min, tzinfo=GAME_ZONE),
    }


def offered_item(progress: Progress, item_id: int, now: datetime) -> ItemTemplate | None:
    shop = _shops(progress).filter(day=now.astimezone(GAME_ZONE).date()).first()
    if not shop or not item_id or not any(row["id"] == item_id for row in shop.offers):
        return None
    return _stock().only("image").filter(pk=item_id).first()


def _save_copy(entry: InventoryItem | PendingLoot, template: ItemTemplate | None) -> None:
    # При замене картинки в каталоге её старый файл удаляется.
    if template and template.image:
        name = f"{uuid4().hex}{Path(template.image.name).suffix}"
        try:
            with template.image.open("rb") as source:
                entry.image.save(name, source, save=False)
        except FileNotFoundError:
            # Пропавшая иллюстрация не должна лишать игрока самой вещи.
            pass
    entry.save()


@transaction.atomic
def trade(
    progress: Progress, action: str, item_id: int, now: datetime, *, offer_index: int | None = None,
) -> str:
    if action != "BUY" or type(item_id) is not int:
        raise StateConflict("Такой сделки нет.")
    # Покупка не разыгрывает новую витрину, даже при повторе вчерашнего запроса.
    shop = _shops(progress).select_for_update().filter(day=now.astimezone(GAME_ZONE).date()).first()
    if not shop:
        raise StateConflict("Ассортимент обновился. Открой магазин заново.")
    # У одинаковых мечей разные остатки. Устаревший запрос не может забрать
    # соседний меч вместо раскупленного. Старый клиент передаёт только ID.
    offer = next((
        row for index, row in enumerate(shop.offers)
        if (offer_index is None or offer_index == index) and row["id"] == item_id and row["remaining"] > 0
    ), None)
    if not offer:
        raise StateConflict("Этого товара уже нет. Обнови магазин.")
    inventory, items = get_inventory(progress.student_id)
    template = None
    if item_id in BASIC_GOODS:
        snapshot = BASIC_GOODS[item_id]
    else:
        template = _stock().select_for_update().filter(pk=item_id).first()
        if template is None:
            raise StateConflict("Этого предмета больше нет у торговца.")
        snapshot = _snapshot(template)
    price = _price(item_id, snapshot)
    if inventory.coins < price:
        raise StateConflict("Не хватает монет.")
    entry = InventoryItem(inventory=inventory, snapshot=snapshot)
    if not _place(items, entry):
        raise StateConflict(NO_BOOK_SPACE if snapshot["category"] == ItemCategory.SPELL else NO_SPACE)
    _save_copy(entry, template)
    inventory.coins -= price
    inventory.save(update_fields=["coins"])
    offer["remaining"] -= 1
    shop.save(update_fields=["offers"])
    return f"Куплено «{snapshot['name']}» за {price} мон."


@transaction.atomic
def receive_reward(
    user_id: int, reward: MonsterReward | MonsterRewardShare, *, progress: Progress | None = None,
) -> str:
    """Одна выдача каждому получателю в транзакции победы после award_victory."""
    if reward.player_id != user_id:
        raise StateConflict("Награда принадлежит другому игроку.")
    inventory, items = get_inventory(user_id)
    inventory.coins += reward.coins
    inventory.save(update_fields=["coins"])
    message = f"Получено {reward.coins} мон."
    if reward.points:
        message += f" Баллы развития +{reward.points}."
    if reward.item_id is None:
        return message

    template = ItemTemplate.objects.select_for_update().filter(pk=reward.item_id).first()
    if template is None:
        raise StateConflict("Предмет награды недоступен. Повтори действие.")
    if template.category == ItemCategory.ACCESSORY:
        return message
    if place_loot(inventory, items, template, progress):
        return f"{message} Получено «{template.name}»."
    return message


def place_loot(
    inventory: Inventory, items: list[InventoryItem], template: ItemTemplate, progress: Progress | None,
) -> bool:
    """Под блокировкой рюкзака положить находку или предложить освободить место."""
    entry = InventoryItem(inventory=inventory, snapshot=_snapshot(template))
    if _place(items, entry):
        _save_copy(entry, template)
        return True
    user_id = inventory.pk
    if not progress or progress.student_id != user_id or not progress.pk:
        raise StateConflict("Не удалось определить место получения добычи.")
    assignment = progress.assignment
    if assignment.private_owner_id is None:
        membership = Membership.objects.get(student_id=user_id, group_id=assignment.group_id)
    elif assignment.private_owner_id == user_id:
        membership = None
    else:
        raise StateConflict("Эта добыча принадлежит другому игроку.")
    pending = PendingLoot(
        inventory=inventory, snapshot=entry.snapshot, progress=progress, membership=membership,
    )
    _save_copy(pending, template)
    return False
