"""Журнал выдач. Автоматические записи создаются вместе с изменением баланса."""
from django.db.models import CharField, F, Value
from django.utils import timezone

from .models import AutomaticGrant, StepGrant


def record_victory_grants(progress, reward, *, shared: bool) -> None:
    win = reward.reward if shared else reward
    details = [win.monster_name, progress.assignment.maze_code]
    if shared:
        details.append("Доля отряда")
    AutomaticGrant.objects.bulk_create([
        AutomaticGrant(
            student_id=progress.student_id, group_id=progress.assignment.group_id,
            source=AutomaticGrant.Source.VICTORY, detail=" · ".join(filter(None, details)),
            resource=resource, amount=amount, created_at=win.created_at,
        )
        for resource, amount in [(StepGrant.Resource.POINTS, reward.points), (StepGrant.Resource.COINS, reward.coins)]
        if amount
    ])


def record_solutions(student_id, payouts, *, contest: int | None = None) -> None:
    # При восстановлении после простоя сохраняем начисления по игровым суткам.
    # Один и тот же момент проводки не подменяем датой решения задачи.
    now = timezone.now()
    AutomaticGrant.objects.bulk_create([
        AutomaticGrant(
            student_id=student_id, created_at=now, source=AutomaticGrant.Source.CODEFORCES,
            resource=resource, amount=amount, detail=(
                f"Перерасчёт за {day:%d.%m.%Y} · контест {contest} · добавлено задач {solved}"
                if contest else f"За {day:%d.%m.%Y} · зачтено задач {solved}"
            ),
        )
        for day, solved, amount in payouts
        for resource in (StepGrant.Resource.POINTS, StepGrant.Resource.STEPS)
    ], batch_size=500)


def grant_history(student_id: int, *, source: str, page: int, page_size: int, resource: str | None = None):
    """Фильтрация и пагинация общего журнала выполняются в БД до сериализации."""
    filters = {"student_id": student_id}
    if resource:
        filters["resource"] = resource
    fields = ("request_id", "student_id", "created_at", "amount", "resource", "group_id",
              "group_name", "issuer", "source", "detail")
    queries = []
    if source in ("ALL", "MANUAL"):
        queries.append(StepGrant.objects.filter(**filters).annotate(
            group_name=F("group__name"), issuer=F("administrator__username"),
            source=Value("MANUAL"), detail=Value(""),
        ).values(*fields))
    if source in ("ALL", "AUTO"):
        queries.append(AutomaticGrant.objects.filter(**filters).annotate(
            group_name=F("group__name"), issuer=Value(None, output_field=CharField()),
        ).values(*fields))
    rows = queries[0].union(*queries[1:], all=True) if len(queries) > 1 else queries[0]
    count = rows.count()
    start = (page - 1) * page_size
    entries = rows.order_by(F("created_at").desc(nulls_last=True), "-request_id")[start:min(start + page_size, count)]
    return {"count": count, "results": entries}
