"""Один обход Codeforces за все пропущенные дни и атомарное начисление по порядку."""

from datetime import UTC, date, datetime, time, timedelta
from typing import NamedTuple
from uuid import uuid4

from django.db import transaction
from django.db.models import F
from django.utils import timezone

from config.game_time import GAME_ZONE
from core.management_api import StateConflict
from users.models import Role, User, codeforces_handle

from .codeforces import PAGE_SIZE, CodeforcesError, Submission, UnknownHandle, fetch_page
from .formula import rewards_for, settled_status
from .grants import record_solutions
from .models import CodeforcesGate, CodeforcesSolve, CodeforcesSync, Membership
from .players import PLAYER_ROLES
from .stats import credit_points, unspent_points
from .steps import credit_steps

DAY = timedelta(days=1)
WINDOW = timedelta(hours=72)
INTERVAL = timedelta(seconds=2)
LEASE = timedelta(seconds=15)
RETRY = timedelta(minutes=2)
DAYTIME_RETRY = timedelta(minutes=15)


class Result(NamedTuple):
    retry_at: datetime | None = None
    error: str = ""


def _retry_at(attempt: datetime) -> datetime:
    local = attempt.astimezone(GAME_ZONE)
    return local + (RETRY if local.hour == 0 else DAYTIME_RETRY)


@transaction.atomic
def reserve_request(*, day: date) -> datetime | None:
    """Один лимит на запросы к профилям и контестам во всех процессах."""
    gate, _ = CodeforcesGate.objects.select_for_update().get_or_create(pk=1)
    now = timezone.now().astimezone(GAME_ZONE)
    if now.date() != day:
        return now
    if gate.next_at and gate.next_at > now:
        return gate.next_at
    gate.next_at = now + INTERVAL
    gate.save(update_fields=["next_at"])
    return None


def _context(student_id: int) -> tuple[User | None, datetime | None]:
    # Порядок блокировок совпадает с ходом и ручной выдачей шагов.
    since = Membership.objects.select_for_update().filter(student_id=student_id).order_by(
        "created_at", "pk"
    ).values_list("created_at", flat=True).first()
    user = User.objects.select_for_update(of=("self",)).select_related("role").filter(
        pk=student_id, is_active=True, role__code__in=PLAYER_ROLES,
    ).first()
    if not user or not codeforces_handle(user.username):
        return None, None
    if user.role.code == Role.Code.STUDENT and since:
        return user, since
    return user, user.date_joined


def status(student: User) -> dict:
    """Локальный снимок всех счётчиков. Пустой кошелёк не создаёт рюкзак."""
    user = User.objects.select_related("step_balance", "inventory", "codeforces_sync").annotate(
        points=F("student_stats__points"),
    ).defer("codeforces_sync__staged").get(pk=student.pk)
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
        "points": unspent_points(user.points, bonus.get("points")),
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
    if not student or not since or since.astimezone(GAME_ZONE).date() >= now.date():
        return Result()
    yesterday = now.date() - DAY
    handle = codeforces_handle(student.username)
    record, _ = CodeforcesSync.objects.get_or_create(student=student)
    if record.settled_day and record.settled_day >= yesterday:
        return Result()
    if record.token and record.last_attempt + LEASE > now:
        return Result(record.last_attempt + LEASE)
    if record.handle == handle and record.error and record.last_attempt:
        retry = _retry_at(record.last_attempt)
        if retry > now:
            return Result(retry)

    if record.settled_day:
        day = record.settled_day + DAY
    elif "start" in record.bonus:
        # До перехода на ночной расчёт последний день мог быть оплачен частично.
        day = date.fromordinal(record.bonus["start"] + 3)
    else:
        day = since.astimezone(GAME_ZONE).date()
    if day > yesterday:
        return Result()

    if wait_until := reserve_request(day=now.date()):
        return Result(wait_until)

    if (
        record.scan_day != day or record.handle != handle or record.member_since != since
        or record.staged.get("role") != student.role.code
        or not record.last_attempt or record.last_attempt.astimezone(GAME_ZONE).date() != now.date()
        or (record.offset > 1 and "days" not in record.staged)
    ):
        # На новую дату и после смены однодневного формата заново читаем страницы.
        record.scan_day = day
        if record.handle != handle:
            record.last_sync = None
            record.bonus.pop("earned", None)
        record.handle = handle
        record.member_since = since
        record.offset = 1
        record.staged = {"role": student.role.code}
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


def _stage(record: CodeforcesSync, page: list[Submission], lower: datetime, cutoff: datetime, end: datetime) -> None:
    days = record.staged.setdefault("days", {})
    for entry in page:
        if entry.verdict != "OK" or not lower <= entry.created_at < end:
            continue
        if len(entry.problem) > 255:
            raise CodeforcesError("Codeforces вернул слишком длинный идентификатор задачи.")
        stamp = int(entry.created_at.timestamp())
        if entry.created_at < cutoff:
            previous = record.staged.setdefault("previous", {})
            previous[entry.problem] = max(stamp, previous.get(entry.problem, 0))
            continue
        problems = days.setdefault(entry.created_at.astimezone(GAME_ZONE).date().isoformat(), {})
        earliest, latest = problems.get(entry.problem, [stamp, stamp])
        problems[entry.problem] = [min(earliest, stamp), max(latest, stamp)]


def _accepted(problems: dict, known: dict[str, datetime]) -> list[datetime]:
    accepted = []
    for problem, (earliest, latest) in problems.items():
        first = datetime.fromtimestamp(earliest, UTC)
        last = datetime.fromtimestamp(latest, UTC)
        previous = known.get(problem)
        # Сравниваем времена отправок, независимо от минуты ночного обхода.
        if not previous or first - previous > WINDOW:
            accepted.append(first)
        if not previous or last > previous:
            known[problem] = last
    return accepted


def save_solve_keys(student: User, saved: dict, known: dict, end: datetime) -> None:
    CodeforcesSolve.objects.bulk_create(
        [
            CodeforcesSolve(student=student, problem=problem, accepted_at=last)
            for problem, last in known.items() if last >= end - WINDOW and last != saved.get(problem)
        ],
        update_conflicts=True, unique_fields=["student", "problem"], update_fields=["accepted_at"],
    )


def credit_solutions(student: User, bonus: dict, payouts: list, *, contest: int | None = None) -> None:
    steps = sum(amount for _, _, amount in payouts)
    if steps:
        credit_steps(student, steps)
        credit_points(student.pk, steps, bonus["points"] // 10)
        record_solutions(student.pk, payouts, contest=contest)


def _settle(student: User, record: CodeforcesSync, start: datetime, end: datetime) -> None:
    # Ключи до начала простоя нужны даже после долгого отключения. Удаляем их
    # только после учёта повторов, относительно последней рассчитанной полуночи.
    solves = CodeforcesSolve.objects.filter(student=student)
    saved = dict(solves.select_for_update().values_list("problem", "accepted_at"))
    known = saved.copy()
    for problem, stamp in record.staged.get("previous", {}).items():
        last = datetime.fromtimestamp(stamp, UTC)
        if problem not in known or last > known[problem]:
            known[problem] = last
    days = record.staged["days"]
    payouts = []
    while start < end:
        accepted = _accepted(days.get(start.date().isoformat(), {}), known)
        # Пустые дни тоже влияют на серию и множитель. В профиле показываем
        # только награду за последние сутки, в баланс зачисляем весь итог.
        start += DAY
        earned = rewards_for(record.bonus, accepted, start)
        record.bonus["earned"] = earned
        if earned > 0:
            payouts.append(((start - DAY).date(), len(accepted), earned))
        record.solved += len(accepted)

    credit_solutions(student, record.bonus, payouts)
    solves.filter(accepted_at__lt=end - WINDOW).delete()
    save_solve_keys(student, saved, known, end)
    record.settled_day = end.date() - DAY
    record.bonus["settled_until"] = int(end.timestamp())
    record.offset = 1
    record.scan_day = None
    record.staged = {}


@transaction.atomic
def _finish(
    ticket: CodeforcesSync, page: list[Submission], *, error: str = "", retry: bool = True,
    private: dict[str, list[Submission]] | None = None,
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
    if (
        not student or since != record.member_since or codeforces_handle(student.username) != record.handle
        or student.role.code != record.staged.get("role")
    ):
        record.error = ""
        record.offset = 1
        record.staged = {}
        if student:
            result = Result(now + INTERVAL)
    elif error:
        result = Result(_retry_at(now) if retry else None, error)
    else:
        start = datetime.combine(record.scan_day, time.min, GAME_ZONE)
        # Граница задаётся до HTTP-запроса, даже если ответ пришёл после полуночи.
        end = datetime.combine(ticket.last_attempt.astimezone(GAME_ZONE).date(), time.min, GAME_ZONE)
        cutoff = _cutoff(record, start, since)
        # У отправки перед полуночью может ещё не быть вердикта. В конце часа
        # выдаём всё подтверждённое, даже если проверка отдельной задачи зависла.
        if now < end + timedelta(minutes=55) and any(
            row.verdict == "TESTING" and max(cutoff, end - DAY) <= row.created_at < end for row in page
        ):
            # Повторный ответ целиком заменяет эту страницу, в том числе отменённые OK.
            record.pending = True
            record.save()
            return Result(now + RETRY)
        # Прежняя очистка могла удалить ключи во время простоя. При восстановлении
        # нескольких суток читаем также предыдущие 72 часа только для проверки повторов.
        lower = max(since, cutoff - WINDOW) if record.settled_day and start + DAY < end else cutoff
        _stage(record, page, lower, cutoff, end)
        if len(page) == PAGE_SIZE and page[-1].created_at >= lower:
            record.pending = True
            record.offset += PAGE_SIZE
            result = Result(now)
        else:
            # Только после последней публичной страницы. Общий ключ задачи и
            # границы периода одинаковы, даже если OK виден в обоих источниках.
            if private:
                _stage(record, private.get(ticket.handle.casefold(), []), lower, cutoff, end)
            _settle(student, record, start, end)
            record.last_sync = now
            if record.settled_day < now.date() - DAY:
                result = Result(now)
    record.save()
    return result


def sync(student_id: int, *, private: dict[str, list[Submission]] | None = None) -> Result:
    """Одна страница. Никаких блокировок базы на время HTTP-запроса."""
    ticket = _claim(student_id)
    if isinstance(ticket, Result):
        return ticket
    try:
        page = fetch_page(ticket.handle, ticket.offset)
        return _finish(ticket, page, private=private)
    except (UnknownHandle, StateConflict) as exc:
        # Неверный хендл или переполненный баланс требуют исправления, а не опроса каждые две минуты.
        return _finish(ticket, [], error=str(exc), retry=False)
    except CodeforcesError as exc:
        return _finish(ticket, [], error=str(exc))
