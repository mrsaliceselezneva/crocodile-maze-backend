from datetime import datetime

from django.db import transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.utils import timezone
from rest_framework.exceptions import NotFound

from catalog.models import ItemCategory
from core.management_api import StateConflict
from expeditions.game_rules import midnight
from expeditions.models import Assignment, Progress
from maze.models import MazeStatus
from users.models import Role, User

from .models import Inventory, InventoryItem
from .rules import move_plan
from .starter import starter_items


def active_runs(user_id: int, now: datetime) -> QuerySet[Progress]:
    """Доступные ученику незавершённые карты, на которых ещё можно играть."""
    today = midnight(now)
    runs = Progress.objects.filter(
        student_id=user_id, student__is_active=True, student__role__code=Role.Code.STUDENT,
        finished_at__isnull=True, assignment__ended_at__isnull=True,
        assignment__maze__status=MazeStatus.IN_USE,
        assignment__group__memberships__student_id=user_id,
    ).exclude(assignment__won_at__lt=today)
    # Как и при входе в игру, пропускаем ещё закрытые для ученика карты очереди.
    finished = Progress.objects.filter(student_id=user_id, finished_at__isnull=False)
    earlier = Assignment.objects.filter(
        group_id=OuterRef("assignment__group_id"), pk__lt=OuterRef("assignment_id"),
        ended_at__isnull=True, maze__status=MazeStatus.IN_USE,
    ).exclude(won_at__lt=today).exclude(pk__in=finished.values("assignment_id"))
    return runs.filter(~Exists(earlier))


def in_combat(user_id: int, *, exclude_assignment: int | None = None) -> bool:
    """Личный рюкзак общий для всех доступных ученику карт."""
    fights = active_runs(user_id, timezone.now()).exclude(battle={})
    if exclude_assignment is not None:
        fights = fights.exclude(assignment_id=exclude_assignment)
    return fights.exists()


@transaction.atomic
def get_inventory(user_id: int) -> tuple[Inventory, list[InventoryItem]]:
    # Строка инвентаря остаётся и после расходования последнего предмета.
    inventory, created = Inventory.objects.select_for_update().get_or_create(owner_id=user_id)
    if created:
        return inventory, InventoryItem.objects.bulk_create(starter_items(inventory))
    return inventory, list(inventory.items.exclude(snapshot__category=ItemCategory.ACCESSORY))


def get_items(user_id: int) -> list[InventoryItem]:
    return get_inventory(user_id)[1]


def ensure_weapon(items: list[InventoryItem]) -> None:
    """Проверить оставшиеся вещи после продажи, выбрасывания или обмена."""
    if not any(item.snapshot["category"] == ItemCategory.WEAPON for item in items):
        raise StateConflict("Оставь хотя бы одно оружие для боя.")


@transaction.atomic
def discard_item(user_id: int, item_id: int) -> list[InventoryItem]:
    from .trade import active_loot

    User.objects.select_for_update(no_key=True).only("pk").get(pk=user_id)
    if in_combat(user_id):
        raise StateConflict("Во время боя нельзя выбрасывать предметы.")
    if active_loot(user_id, timezone.now()).exists():
        raise StateConflict("Сначала реши, что делать с добычей в лабиринте.")
    items = get_items(user_id)
    target = next((entry for entry in items if entry.pk == item_id), None)
    if target is None:
        raise NotFound("Предмет не найден в твоём рюкзаке.")
    items.remove(target)
    if target.snapshot["category"] == ItemCategory.WEAPON:
        ensure_weapon(items)
    target.delete()
    return items


@transaction.atomic
def move_item(user_id: int, item_id: int, slot: str) -> list[InventoryItem]:
    # Как в обработчике хода, сначала блокируем игрока, затем его инвентарь.
    # Назначение и прохождение читаем без блокировки, чтобы не инвертировать порядок.
    User.objects.select_for_update(no_key=True).only("pk").get(pk=user_id)
    if in_combat(user_id):
        raise StateConflict("Сейчас идёт бой. Чтобы сменить оружие, используй обмен в бою.")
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
