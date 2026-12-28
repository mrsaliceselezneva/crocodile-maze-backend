from datetime import datetime

from django.db import transaction
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from catalog.models import ItemCategory
from core.management_api import StateConflict
from expeditions.game_rules import closed_assignments, earlier_open
from expeditions.models import Progress, StudentStats
from expeditions.personal import private_access
from maze.models import MazeStatus
from users.models import Role, User

from .models import Inventory, InventoryItem
from .rules import bag_capacity, is_bag, move_plan
from .starter import starter_items


def active_runs(user_id: int | OuterRef, now: datetime) -> QuerySet[Progress]:
    """Только доступные игроку карты. Для личной копии учитываем расписание назначения."""
    earlier = earlier_open(OuterRef("assignment__group_id"), OuterRef("assignment_id"), now)
    group = Q(
        student__role__code=Role.Code.STUDENT, assignment__maze__status=MazeStatus.IN_USE,
        assignment__group__memberships__student_id=F("student_id"),
    ) & ~closed_assignments(now, "assignment__") & ~Exists(earlier)
    return Progress.objects.filter(
        group | private_access(now), student_id=user_id, student__is_active=True,
        finished_at__isnull=True, assignment__ended_at__isnull=True,
    )


def in_combat(user_id: int, *, exclude_assignment: int | None = None) -> bool:
    """Личный рюкзак общий для всех доступных игроку карт."""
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


def player_bag_slots(user_id: int) -> int:
    strength = StudentStats.objects.filter(student_id=user_id).values_list("strength", flat=True).first()
    return bag_capacity(strength or 1)


def ensure_weapon(items: list[InventoryItem]) -> None:
    """Проверить оставшиеся вещи после выбрасывания или обмена."""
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
        bag_slots = player_bag_slots(user_id)
        if is_bag(slot) and int(slot[4:]) > bag_slots:
            raise ValidationError({"slot": ["Эта ячейка рюкзака ещё не открыта."]})
        plan = move_plan(items, moving, slot, bag_slots)
        for entry, destination in plan.items():
            entry.slot = destination
        InventoryItem.objects.bulk_update(list(plan), ["slot"])
    return items
