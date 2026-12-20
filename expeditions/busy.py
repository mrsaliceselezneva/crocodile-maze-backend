from django.db.models import F

from core.management_api import StateConflict
from users.models import Role

from .models import Progress


class BusyCell(StateConflict):
    default_code = "busy_cell"
    default_detail = {
        "code": default_code,
        "detail": "Там уже идёт бой. Лучше пока туда не идти. Всё равно продолжить?",
    }


def warn_if_busy(progress: Progress, target: int, confirmed: bool) -> None:
    """Проверяется под блокировкой назначения до изменения позиции и баланса."""
    if confirmed:
        return
    fighting = Progress.objects.filter(
        assignment_id=progress.assignment_id, position=target, finished_at__isnull=True,
        student__memberships__group_id=F("assignment__group_id"),
        student__is_active=True, student__role__code=Role.Code.STUDENT,
    ).exclude(student_id=progress.student_id).exclude(battle={})
    if fighting.exists():
        raise BusyCell()
