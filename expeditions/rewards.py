"""Ночной расчёт Codeforces. Страницы собираются отдельно, расчёт суток атомарный."""

from datetime import UTC, datetime, time, timedelta
from typing import NamedTuple
from uuid import uuid4

from django.db import transaction
from django.utils import timezone

from config.game_time import GAME_ZONE
from core.management_api import StateConflict
from users.models import Role, User, codeforces_handle

from .codeforces import PAGE_SIZE, CodeforcesError, Submission, UnknownHandle, fetch_page
from .formula import rewards_for, settled_status
from .group_services import credit_steps
from .models import CodeforcesGate, CodeforcesSolve, CodeforcesSync, Membership
from .stats import credit_points

DAY = timedelta(days=1)
WINDOW = timedelta(hours=72)
INTERVAL = timedelta(seconds=2)
LEASE = timedelta(seconds=15)
RETRY = timedelta(minutes=2)


class Result(NamedTuple):
    retry_at: datetime | None = None
    error: str = ""


def cleanup() -> int:
    # Незавершённый расчёт можно повторить за трое суток. Для самого раннего
    # из этих дней всё ещё нужна защита от повторов за предшествующие 72 часа.
    earliest = timezone.now().astimezone(GAME_ZONE).date() - 3 * DAY
    cutoff = datetime.combine(earliest, time.min, GAME_ZONE) - WINDOW
    deleted, _ = CodeforcesSolve.objects.filter(accepted_at__lt=cutoff).delete()
    return deleted


def _context(student_id: int) -> tuple[User | None, datetime | None]:
    # Порядок блокировок совпадает с ходом и ручной выдачей шагов.
    since = Membership.objects.select_for_update().filter(student_id=student_id).order_by(
        "created_at", "pk"
    ).values_list("created_at", flat=True).first()
    student = User.objects.select_for_update(of=("self",)).filter(
        pk=student_id, is_active=True, role__code=Role.Code.STUDENT,
    ).first()
    if not student or not codeforces_handle(student.username):
        return None, None
    return student, since or student.date_joined


def status(student: User) -> dict:
    """Локальный снимок всех счётчиков. Пустой кошелёк не создаёт рюкзак."""
    user = User.objects.select_related("step_balance", "inventory", "codeforces_sync").defer(
        "codeforces_sync__staged"
    ).get(pk=student.pk)
    record = getattr(user, "codeforces_sync", None)
    bonus = record.bonus if record else {}
    settled = record.settled_day if record else None
    balance = getattr(user, "step_balance", None)
    inventory = getattr(user, "inventory", None)
    handle = codeforces_handle(user.username)
    current = bool(record and handle and record.handle == handle)
    # Не приписываем новому хендлу результат последней проверки прежнего.
    summary = settled_status(bonus, settled)
    if not current or record.last_sync is None:
        settled = None
        summary["yesterday"] = 0
    return {
        "handle": handle, "active": bool(handle),
        "earned": bonus.get("earned") if settled else None,
        "steps": balance.steps if balance else 0, "coins": inventory.coins if inventory else 0,
        "solved": record.solved if record else 0,
        "settled_day": settled,
        "last_sync": record.last_sync if current else None,
        "pending": record.pending if current else False,
        "error": record.error if current else "",
        **summary,
    }


@transaction.atomic
def _claim(student_id: int) -> CodeforcesSync | Result:
    student, since = _context(student_id)
    now = timezone.now().astimezone(GAME_ZONE)
    if not student or now.hour != 0:
        return Result()
    yesterday = now.date() - DAY
    handle = codeforces_handle(student.username)
    record, _ = CodeforcesSync.objects.get_or_create(student=student)
    if record.settled_day and record.settled_day >= yesterday:
        return Result()
    if record.token and record.last_attempt + LEASE > now:
        return Result(record.last_attempt + LEASE)
    if record.handle == handle and record.error and record.last_attempt and record.last_attempt + RETRY > now:
        return Result(record.last_attempt + RETRY)

    # Один лимит на все процессы. Запрос к Codeforces пойдёт после commit.
    gate, _ = CodeforcesGate.objects.select_for_update().get_or_create(pk=1)
    now = timezone.now().astimezone(GAME_ZONE)
    if now.hour != 0:
        return Result()
    if gate.next_at and gate.next_at > now:
        return Result(gate.next_at)
    gate.next_at = now + INTERVAL
    gate.save(update_fields=["next_at"])

    # Новый ученик начинает со вчера. После сбоя сначала завершаем пропущенные дни.
    start = record.settled_day + DAY if record.settled_day else record.scan_day or yesterday
    day = max(start, now.date() - 3 * DAY)
    if (
        record.scan_day != day or record.handle != handle or record.member_since != since
        or not record.last_attempt or record.last_attempt.astimezone(GAME_ZONE).date() != now.date()
    ):
        # Позиция прошлой ночи больше не указывает на ту же страницу.
        record.scan_day = day
        if record.handle != handle:
            record.last_sync = None
            record.bonus.pop("earned", None)
        record.handle = handle
        record.member_since = since
        record.offset = 1
        record.staged = {}
    record.pending = True
    record.error = ""
    record.token = uuid4()
    record.last_attempt = now
    record.save()
    return record


def _cutoff(record: CodeforcesSync, start: datetime, since: datetime) -> datetime:
    if record.settled_day is None:
        return max(start, since)
    settled_until = record.bonus.get("settled_until")
    if settled_until is None:
        # До смены календаря сутки закрывались на час позже. Этот час уже рассчитан,
        # даже если у отправки успел измениться вердикт или удалены ключи повторов.
        previous_end = datetime.combine(record.settled_day + DAY, time.min, GAME_ZONE) + timedelta(hours=1)
    else:
        previous_end = datetime.fromtimestamp(settled_until, UTC)
    return max(start, since, previous_end)


def _stage(record: CodeforcesSync, page: list[Submission], start: datetime, end: datetime) -> None:
    for entry in page:
        if entry.verdict != "OK" or not start <= entry.created_at < end:
            continue
        if len(entry.problem) > 255:
            raise CodeforcesError("Codeforces вернул слишком длинный идентификатор задачи.")
        stamp = int(entry.created_at.timestamp())
        earliest, latest = record.staged.get(entry.problem, [stamp, stamp])
        record.staged[entry.problem] = [min(earliest, stamp), max(latest, stamp)]


def _accepted(student: User, record: CodeforcesSync) -> list[datetime]:
    known = {
        row.problem: row for row in CodeforcesSolve.objects.select_for_update().filter(
            student=student, problem__in=record.staged
        )
    }
    accepted, created, updated = [], [], []
    for problem, (earliest, latest) in record.staged.items():
        first = datetime.fromtimestamp(earliest, UTC)
        last = datetime.fromtimestamp(latest, UTC)
        row = known.get(problem)
        # Сравниваем времена отправок, независимо от минуты ночного обхода.
        if not row or first - row.accepted_at > WINDOW:
            accepted.append(first)
        if not row:
            created.append(CodeforcesSolve(student=student, problem=problem, accepted_at=last))
        elif last > row.accepted_at:
            row.accepted_at = last
            updated.append(row)
    CodeforcesSolve.objects.bulk_create(created)
    CodeforcesSolve.objects.bulk_update(updated, ["accepted_at"])
    return accepted


@transaction.atomic
def _finish(
    ticket: CodeforcesSync, page: list[Submission], *, error: str = "", retry: bool = True,
) -> Result:
    student, since = _context(ticket.student_id)
    record = CodeforcesSync.objects.select_for_update().filter(
        student_id=ticket.student_id, token=ticket.token
    ).first()
    if not record:
        return Result()
    now = timezone.now().astimezone(GAME_ZONE)
    record.token = None
    record.pending = False
    record.error = error
    result = Result()
    if not student or since != record.member_since or codeforces_handle(student.username) != record.handle:
        record.error = ""
        record.offset = 1
        record.staged = {}
        if student:
            result = Result(now + INTERVAL)
    elif error:
        result = Result(now + RETRY if retry else None, error)
    else:
        start = datetime.combine(record.scan_day, time.min, GAME_ZONE)
        end = start + DAY
        cutoff = _cutoff(record, start, since)
        # У отправки перед полуночью может ещё не быть вердикта. В конце часа
        # выдаём всё подтверждённое, даже если проверка отдельной задачи зависла.
        if now.hour == 0 and now.minute < 55 and any(
            row.verdict == "TESTING" and cutoff <= row.created_at < end for row in page
        ):
            # Повторный ответ целиком заменяет эту страницу, в том числе отменённые OK.
            record.pending = True
            record.save()
            return Result(now + RETRY)
        _stage(record, page, cutoff, end)
        if len(page) == PAGE_SIZE and page[-1].created_at >= cutoff:
            record.pending = True
            record.offset += PAGE_SIZE
            result = Result(now)
        else:
            accepted = _accepted(student, record)
            steps = rewards_for(record.bonus, accepted, end)
            if steps:
                credit_steps(student, steps)
                credit_points(student.pk, steps, record.bonus["points"] // 10)
            CodeforcesSolve.objects.filter(student=student, accepted_at__lt=end - WINDOW).delete()
            record.solved += len(accepted)
            record.offset = 1
            record.last_sync = now
            record.settled_day = record.scan_day
            record.bonus["settled_until"] = int(end.timestamp())
            record.bonus["earned"] = steps
            record.scan_day = None
            record.staged = {}
            if record.settled_day < now.date() - DAY:
                result = Result(now)
    record.save()
    return result


def sync(student_id: int) -> Result:
    """Одна страница. Никаких блокировок базы на время HTTP-запроса."""
    ticket = _claim(student_id)
    if isinstance(ticket, Result):
        return ticket
    try:
        page = fetch_page(ticket.handle, ticket.offset)
        return _finish(ticket, page)
    except (UnknownHandle, StateConflict) as exc:
        # Неверный хендл или переполненный баланс требуют исправления, а не опроса каждые две минуты.
        return _finish(ticket, [], error=str(exc), retry=False)
    except CodeforcesError as exc:
        return _finish(ticket, [], error=str(exc))
