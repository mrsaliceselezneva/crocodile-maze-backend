from django.db.models import F

from core.management_api import StateConflict
from users.models import Role

from .models import Progress


class BusyCell(StateConflict):
    default_code = "busy_cell"
    default_detail = {
        "code": default_code,
        "detail": "Монстр уже сражается с другим учеником. Подожди или выбери другой проход. Шаг сохранён.",
    }


def other_players(progress: Progress):
    return Progress.objects.filter(
        assignment_id=progress.assignment_id, finished_at__isnull=True,
        student__memberships__group_id=F("assignment__group_id"),
        student__is_active=True, student__role__code=Role.Code.STUDENT,
    ).exclude(student_id=progress.student_id).exclude(battle={"defeated": True})


def is_busy(progress: Progress, target: int) -> bool:
    return other_players(progress).filter(position=target).exclude(battle={}).exists()


def warn_if_busy(progress: Progress, target: int) -> None:
    """Проверяется под блокировкой назначения до изменения позиции и баланса."""
    if is_busy(progress, target):
        raise BusyCell()
