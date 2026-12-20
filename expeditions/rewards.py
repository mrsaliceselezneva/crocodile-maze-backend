"""Проверка одной страницы Codeforces и однократное начисление за задачу в окне 72 ч."""

from datetime import datetime, timedelta
from math import ceil
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from core.management_api import StateConflict
from users.models import Role, User

from .codeforces import PAGE_SIZE, CodeforcesError, Submission, fetch_page
from .formula import bonus_status, rewards_for
from .group_services import credit_steps
from .models import CodeforcesGate, CodeforcesSolve, CodeforcesSync, Membership

WINDOW = timedelta(hours=72)
INTERVAL = timedelta(seconds=2)
# После сбоя процесса разрешаем другому воркеру повторить незавершённую страницу.
LEASE = timedelta(seconds=15)


def cleanup() -> int:
    """Очистить только временные ключи для защиты от повторного начисления."""
    deleted, _ = CodeforcesSolve.objects.filter(accepted_at__lt=timezone.now() - WINDOW).delete()
    return deleted


def _context(student_id: int, *, lock: bool) -> tuple[User | None, datetime | None]:
    groups = Membership.objects.filter(student_id=student_id).order_by("created_at", "pk")
    users = User.objects.filter(pk=student_id).select_related("role")
    # Как при ходе и выдаче шагов администратором, сначала блокируем членство, потом аккаунт.
    if lock:
        groups = groups.select_for_update()
        users = users.select_for_update(of=("self",))
    since = groups.values_list("created_at", flat=True).first()
    student = users.first()
    if not student or not student.is_active or student.role.code != Role.Code.STUDENT:
        since = None
    return student, since


def status(student: User) -> dict:
    """Чтение локальных итогов без обращения к Codeforces и записи в базу."""
    user, since = _context(student.pk, lock=False)
    record = CodeforcesSync.objects.filter(student_id=student.pk).first()
    active = since is not None
    handle = user.username if user else student.username
    current = active and record and record.handle == handle and record.member_since == since
    next_at = CodeforcesGate.objects.filter(pk=1).values_list("next_at", flat=True).first()
    now = timezone.now()
    retry = max(0, ceil((next_at - now).total_seconds())) if active and next_at else 0
    if current and record.token and record.last_attempt + LEASE > now:
        retry = max(1, retry)
    return {
        "handle": handle, "solved": record.solved if record else 0,
        "last_sync": record.last_sync if current else None,
        "pending": record.pending if current else False,
        "retry_after": retry, "error": record.error if current else "", "active": active,
        **bonus_status(record.bonus if record else {}, now),
    }


@transaction.atomic
def _claim(student_id: int) -> CodeforcesSync | None:
    student, since = _context(student_id, lock=True)
    if not student or since is None:
        return None

    record, _ = CodeforcesSync.objects.get_or_create(student=student)
    if record.handle != student.username or record.member_since != since:
        # Изменился хендл или начало учитываемого периода. Старый курсор больше не подходит.
        record.handle = student.username
        record.member_since = since
        record.offset = 1
        record.last_sync = record.token = None
    if record.token and record.last_attempt + LEASE > timezone.now():
        return None

    # Одна строка на весь сервер, включая запросы из API и планировщика.
    gate, _ = CodeforcesGate.objects.select_for_update().get_or_create(pk=1)
    now = timezone.now()
    record.pending = True
    record.error = ""
    if gate.next_at and gate.next_at > now:
        record.save()
        return None

    gate.next_at = now + INTERVAL
    gate.save(update_fields=["next_at"])
    record.token = uuid4()
    record.last_attempt = now
    record.save()
    return record


def _accepted(student: User, page: list[Submission], cutoff: datetime, now: datetime) -> list[datetime]:
    # Страница идёт от новых к старым. Для дневного бонуса берём первый OK задачи
    # на странице, а защиту от повторов продлеваем по времени последнего OK.
    first, latest = {}, {}
    for entry in page:
        if entry.verdict != "OK" or not cutoff <= entry.created_at <= now:
            continue
        if len(entry.problem) > 255:
            raise CodeforcesError("Codeforces вернул слишком длинный идентификатор задачи.")
        first[entry.problem] = entry.created_at
        latest.setdefault(entry.problem, entry.created_at)

    known = {
        row.problem: row for row in CodeforcesSolve.objects.select_for_update().filter(
            student=student, problem__in=latest
        )
    }
    accepted, created, updated = [], [], []
    for problem, instant in latest.items():
        row = known.get(problem)
        if not row or row.accepted_at < now - WINDOW:
            accepted.append(first[problem])
        if not row:
            created.append(CodeforcesSolve(student=student, problem=problem, accepted_at=instant))
        elif instant > row.accepted_at:
            row.accepted_at = instant
            updated.append(row)
    CodeforcesSolve.objects.bulk_create(created)
    CodeforcesSolve.objects.bulk_update(updated, ["accepted_at"])
    return accepted


@transaction.atomic
def _finish(ticket: CodeforcesSync, page: list[Submission], error: str = "") -> None:
    student, since = _context(ticket.student_id, lock=True)
    record = CodeforcesSync.objects.filter(student_id=ticket.student_id, token=ticket.token).first()
    if not record:
        return  # Более новый запрос уже занял этот курсор.
    record.token = None
    record.pending = False
    record.error = error
    if not student or since != record.member_since or student.username != record.handle:
        # Пока шёл запрос, ученика могли исключить, переименовать или сменить ему роль.
        record.error = ""
        record.offset = 1
    elif not error:
        now = timezone.now()
        cutoff = max(now - WINDOW, since)
        accepted = _accepted(student, page, cutoff, now)
        steps = rewards_for(record.bonus, accepted, now)
        if steps:
            credit_steps(student, steps)
        record.solved += len(accepted)
        record.pending = len(page) == PAGE_SIZE and page[-1].created_at >= cutoff
        if record.pending:
            record.offset += PAGE_SIZE
        else:
            # Каждый новый проход перечитывает окно целиком, в том числе поздние вердикты.
            record.offset = 1
            record.last_sync = now
    record.save()


def sync(student: User) -> dict:
    """Занять слот и получить одну страницу, отпустив блокировки на время HTTP-запроса."""
    ticket = _claim(student.pk)
    if ticket:
        try:
            page = fetch_page(ticket.handle, ticket.offset)
            _finish(ticket, page)
        except (CodeforcesError, StateConflict) as exc:
            # Сбой не сдвигает курсор и не откатывает уже успешно обработанные страницы.
            _finish(ticket, [], error=str(exc))
    return status(student)
