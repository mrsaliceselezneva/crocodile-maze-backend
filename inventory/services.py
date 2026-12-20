from django.db import transaction
from rest_framework.exceptions import NotFound

from .models import Inventory, InventoryItem
from .rules import move_plan
from .starter import starter_items


@transaction.atomic
def get_inventory(user_id: int) -> tuple[Inventory, list[InventoryItem]]:
    # Строка инвентаря остаётся и после расходования последнего предмета.
    inventory, created = Inventory.objects.select_for_update().get_or_create(owner_id=user_id)
    if created:
        return inventory, InventoryItem.objects.bulk_create(starter_items(inventory))
    return inventory, list(inventory.items.all())


def get_items(user_id: int) -> list[InventoryItem]:
    return get_inventory(user_id)[1]


@transaction.atomic
def move_item(user_id: int, item_id: int, slot: str) -> list[InventoryItem]:
    items = get_items(user_id)
    moving = next((entry for entry in items if entry.pk == item_id), None)
    if moving is None:
        raise NotFound("Предмет не найден в твоём рюкзаке.")
    if moving.slot != slot:
        plan = move_plan(items, moving, slot)
        for entry, destination in plan.items():
            entry.slot = destination
        InventoryItem.objects.bulk_update(list(plan), ["slot"])
    return items
