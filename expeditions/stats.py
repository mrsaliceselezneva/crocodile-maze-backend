"""Постоянные характеристики игрока и баллы за решения задач и победы над боссами."""

from django.db import transaction
from django.db.models import Case, F, When
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from config.game_time import GAME_ZONE
from core.management_api import StateConflict
from inventory.models import ARMOR, InventoryItem
from inventory.services import active_runs, in_combat
from users.models import User

from .equipment import current_health, current_mana, health_limit, mana_limit
from .models import CodeforcesSync, StudentStats
from .players import PLAYER_ROLES
from .steps import settle_dexterity

MAX_STAT = 2**31 - 1  # PositiveIntegerField
UPGRADES = ("strength", "dexterity", "intellect", "max_health", "max_mana")
StatsState = dict[str, int | bool | None | dict[str, int]]


def upgrade_cost(value: int) -> int:
    """Цена зависит только от текущей базовой величины выбранной характеристики."""
    return 5 + value // 5


def stats_for(student_id: int) -> dict[str, int]:
    """Бой запрашивает только характеристики, не создавая запись."""
    row = StudentStats.objects.filter(student_id=student_id).values(*UPGRADES).first()
    if row is not None:
        return row
    initial = StudentStats()
    return {key: getattr(initial, key) for key in UPGRADES}


def unspent_points(balance: int | None, legacy_tenths: int | None) -> int:
    # Старые награды учитываем только до появления StudentStats. Нулевой баланс уже мог быть потрачен.
    return balance if balance is not None else (legacy_tenths or 0) // 10


def _initial_points(student_id: int) -> int:
    points = CodeforcesSync.objects.filter(student_id=student_id).values_list("bonus__points", flat=True).first()
    return unspent_points(None, points)


def lock_stats(student_id: int) -> StudentStats:
    """Получить баланс для изменения под блокировкой аккаунта ученика."""
    stats, _ = StudentStats.objects.select_for_update().get_or_create(
        student_id=student_id, defaults={"points": lambda: _initial_points(student_id)},
    )
    return stats


def credit_points(student_id: int, amount: int, total: int | None = None) -> None:
    """В транзакции под блокировкой User. Ночной расчёт передаёт total уже с учётом amount."""
    updated = StudentStats.objects.filter(student_id=student_id).update(
        points=F("points") + amount, revision=F("revision") + 1,
    )
    if not updated:
        if total is None:
            # Первой записью в балансе может стать награда босса.
            total = _initial_points(student_id) + amount
        StudentStats.objects.create(student_id=student_id, points=total, revision=1)


def equipped_limits(student_id: int) -> tuple[int, int]:
    armor = InventoryItem.objects.filter(
        inventory_id=student_id, slot__in=ARMOR,
    ).values_list("snapshot", flat=True)
    stats = stats_for(student_id)
    return health_limit(stats["max_health"], armor), mana_limit(stats["max_mana"], armor)


def _state(stats: StudentStats, assignment_id: int | None, *, group_id: int | None = None) -> StatsState:
    armor = InventoryItem.objects.filter(
        inventory_id=stats.student_id, slot__in=ARMOR,
    ).values_list("snapshot", flat=True)
    limit = health_limit(stats.max_health, armor)
    capacity = mana_limit(stats.max_mana, armor)
    now = timezone.now()
    active = active_runs(stats.student_id, now)
    # В карточке группы даже признак боя относится только к доступному прохождению.
    if group_id is not None:
        active = active.filter(assignment__group_id=group_id)
        if assignment_id is not None:
            active = active.filter(assignment_id=assignment_id)
    runs = list(active.annotate(
        game_id=Case(
            When(assignment__private_owner__isnull=False, then=F("assignment__private_source_id")),
            default=F("assignment_id"),
        ),
    ).only(
        "assignment_id", "companion", "companion_day", "banshee_saves", "tent_rest_day", "battle", "wounds", "mana_spent", "tent_day", "camp_day",
    ))
    for run in runs:
        run.apply_rest(now, limit=limit, mana=capacity)
    fight = next((run for run in runs if run.battle), None)
    if assignment_id is not None:
        selected = next((run for run in runs if run.game_id == assignment_id), None)
    elif fight or len(runs) <= 1:
        selected = fight or next(iter(runs), None)
    else:
        # Вне лабиринта у героя с несколькими прохождениями нет единого запаса HP.
        selected = None
    limits_only = selected is None and (group_id is not None or (assignment_id is None and len(runs) > 1))
    base = {key: getattr(stats, key) for key in UPGRADES}
    return {
        "health": None if limits_only else current_health(limit, selected), "health_limit": limit,
        "mana": None if limits_only else current_mana(capacity, selected), "mana_limit": capacity,
        **base, "costs": {key: upgrade_cost(value) for key, value in base.items()},
        "points": stats.points, "revision": stats.revision, "in_battle": fight is not None,
    }


def stats_state(student_id: int, assignment_id: int | None = None, *, group_id: int | None = None) -> StatsState:
    stats = StudentStats.objects.filter(student_id=student_id).first()
    if stats is None:
        stats = StudentStats(student_id=student_id, points=_initial_points(student_id))
    return _state(stats, assignment_id, group_id=group_id)


@transaction.atomic
def upgrade(
    student: User, stat: str, revision: int, *, assignment_id: int | None = None,
) -> StatsState:
    # Та же блокировка ученика, что при начале боя и расчёте задач.
    if not User.objects.select_for_update(of=("self",)).filter(
        pk=student.pk, role__code__in=PLAYER_ROLES, is_active=True, session_version=student.session_version,
    ).exists():
        raise PermissionDenied("Доступ к игре изменился.")
    if in_combat(student.pk):
        raise StateConflict("Сначала заверши бой.")
    stats = lock_stats(student.pk)
    if revision != stats.revision:
        raise StateConflict("Характеристики изменились. Обнови данные.")
    if stat not in UPGRADES:
        raise StateConflict("Выберите характеристику.")
    value = getattr(stats, stat)
    if value >= MAX_STAT:
        raise StateConflict("Характеристика уже достигла максимума.")
    cost = upgrade_cost(value)
    if stats.points < cost:
        raise StateConflict(f"Недостаточно баллов развития. Стоимость улучшения — {cost}.")
    if stat == "dexterity" and (value + 1) % 10 == 0:
        settle_dexterity(student, stats, timezone.now().astimezone(GAME_ZONE).date(), gained=1)
    setattr(stats, stat, value + 1)
    stats.points -= cost
    stats.revision += 1
    stats.save(update_fields=[stat, "points", "revision"])
    return _state(stats, assignment_id)
