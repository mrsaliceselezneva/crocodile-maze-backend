"""Общий баланс игрока и ежедневные шаги за базовую ловкость."""

from datetime import date, timedelta

from django.db import transaction
from django.db.models import Q
from rest_framework.exceptions import ValidationError

from core.management_api import StateConflict
from users.models import User

from .models import AutomaticGrant, StepBalance, StepGrant, StudentStats
from .players import PLAYER_ROLES

MAX_STEPS = 2_147_483_647


def credit_steps(student: User, amount: int) -> int:
    """Вызывать внутри atomic после блокировки User, в том числе для первого начисления."""
    if type(amount) is not int or amount < 1:
        raise ValidationError({"amount": ["Укажите положительное целое число шагов."]})
    balance, _ = StepBalance.objects.select_for_update().get_or_create(student=student)
    if balance.steps + amount > MAX_STEPS:
        raise StateConflict("Превышен максимальный баланс шагов.")
    balance.steps += amount
    balance.save(update_fields=["steps"])
    return balance.steps


def dexterity_days(last: date | None, today: date) -> int:
    return max(0, (today - last).days) if last else 1


def settle_dexterity(student: User, stats: StudentStats, today: date, *, gained: int = 0) -> None:
    """Под блокировкой User. При улучшении stats ещё хранит старое значение."""
    last = stats.dexterity_day
    days = dexterity_days(last, today)
    # Новый десяток даёт один шаг сегодня. Пропущенные дни оплачиваются по прежней ставке.
    amount = days * (stats.dexterity // 10) + gained
    if amount:
        credit_steps(student, amount)
        period = f"{today:%d.%m.%Y}"
        if last and days > 1 and stats.dexterity >= 10:
            period = f"{last + timedelta(days=1):%d.%m.%Y} — {period}"
        AutomaticGrant.objects.create(
            student=student, source=AutomaticGrant.Source.DEXTERITY, resource=StepGrant.Resource.STEPS,
            amount=amount, detail=f"За {period}" + (" · повышение ловкости" if gained else ""),
        )
        stats.dexterity_day = today
        stats.save(update_fields=["dexterity_day"])


def daily_steps(today: date) -> list[int]:
    """Бонус независим от наличия решений, хендла и доступности Codeforces."""
    due = StudentStats.objects.filter(
        Q(dexterity_day__isnull=True) | Q(dexterity_day__lt=today), dexterity__gte=10,
    )
    full = []
    for pk in due.order_by("student_id").values_list("student_id", flat=True).iterator():
        try:
            with transaction.atomic():
                student = User.objects.select_for_update(of=("self",)).select_related("role").filter(pk=pk).first()
                stats = due.filter(student_id=pk).first()
                if not student or not stats:
                    continue
                if student.is_active and student.role.code in PLAYER_ROLES:
                    settle_dexterity(student, stats, today)
                else:
                    # После возвращения в игру нельзя получить шаги за дни без доступа.
                    stats.dexterity_day = today
                    stats.save(update_fields=["dexterity_day"])
        except StateConflict:
            # Переполненный баланс одного героя не останавливает остальных.
            full.append(pk)
    return full
