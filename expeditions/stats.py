"""Постоянные характеристики ученика и баллы за решения задач."""

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from core.management_api import StateConflict
from inventory.models import ARMOR, InventoryItem
from inventory.services import active_runs, in_combat
from users.models import Role, User

from .equipment import current_health, health_limit
from .models import CodeforcesSync, StudentStats

UPGRADE_COST = 10
# Прибавка за одно улучшение, максимум без экипировки.
UPGRADES = {"strength": (1, 6), "dexterity": (1, 6), "intellect": (1, 6), "max_health": (2, 20)}


def stats_for(student_id: int) -> dict[str, int]:
    """Бой запрашивает только четыре характеристики, не создавая запись."""
    row = StudentStats.objects.filter(student_id=student_id).values(*UPGRADES).first()
    if row is not None:
        return row
    initial = StudentStats()
    return {key: getattr(initial, key) for key in UPGRADES}


def _initial_points(student_id: int) -> int:
    # До первого изменения баланса все целые награды за задачи ещё не потрачены.
    points = CodeforcesSync.objects.filter(student_id=student_id).values_list("bonus__points", flat=True).first()
    return (points or 0) // 10


def credit_points(student_id: int, amount: int, total: int) -> None:
    """В транзакции ночного расчёта под блокировкой User. total уже включает amount."""
    updated = StudentStats.objects.filter(student_id=student_id).update(
        points=F("points") + amount, revision=F("revision") + 1,
    )
    if not updated:
        StudentStats.objects.create(student_id=student_id, points=total, revision=1)


def _state(stats: StudentStats, assignment_id: int | None) -> dict[str, int | bool | None]:
    armor = InventoryItem.objects.filter(
        inventory_id=stats.student_id, slot__in=ARMOR,
    ).values_list("snapshot", flat=True)
    limit = health_limit(stats.max_health, armor)
    runs = list(active_runs(stats.student_id, timezone.now()).only("assignment_id", "battle", "wounds"))
    fight = next((run for run in runs if run.battle), None)
    if assignment_id is not None:
        # Вход на новую карту ещё не создаёт строку Progress.
        selected = next((run for run in runs if run.assignment_id == assignment_id), None)
        health = current_health(limit, selected)
    elif fight or len(runs) <= 1:
        health = current_health(limit, fight or next(iter(runs), None))
    else:
        # Вне лабиринта у героя с несколькими прохождениями нет единого запаса HP.
        health = None
    return {
        "health": health, "health_limit": limit,
        **{key: getattr(stats, key) for key in UPGRADES},
        "points": stats.points, "revision": stats.revision, "in_battle": fight is not None,
    }


def stats_state(student_id: int, assignment_id: int | None = None) -> dict[str, int | bool | None]:
    stats = StudentStats.objects.filter(student_id=student_id).first()
    if stats is None:
        stats = StudentStats(student_id=student_id, points=_initial_points(student_id))
    return _state(stats, assignment_id)


@transaction.atomic
def upgrade(
    student: User, stat: str, revision: int, *, assignment_id: int | None = None,
) -> dict[str, int | bool | None]:
    # Та же блокировка ученика, что при начале боя и расчёте задач.
    if not User.objects.select_for_update(of=("self",)).filter(
        pk=student.pk, role__code=Role.Code.STUDENT, is_active=True, session_version=student.session_version,
    ).exists():
        raise PermissionDenied("Доступ к игре изменился.")
    if in_combat(student.pk):
        raise StateConflict("Сначала заверши бой.")
    stats, _ = StudentStats.objects.select_for_update().get_or_create(
        student_id=student.pk, defaults={"points": lambda: _initial_points(student.pk)},
    )
    if revision != stats.revision:
        raise StateConflict("Характеристики изменились. Обнови данные.")
    amount, maximum = UPGRADES[stat]
    value = getattr(stats, stat)
    if value + amount > maximum:
        raise StateConflict("Характеристика уже достигла максимума.")
    if stats.points < UPGRADE_COST:
        raise StateConflict("Для улучшения нужно 10 баллов развития.")
    setattr(stats, stat, value + amount)
    stats.points -= UPGRADE_COST
    stats.revision += 1
    stats.save(update_fields=[stat, "points", "revision"])
    return _state(stats, assignment_id)
