"""Дозачёт проверенных первых OK закрытого контеста из журнала организатора."""
import re
from datetime import date, datetime, time

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from config.game_time import GAME_ZONE
from core.management_api import StateConflict
from users.models import codeforces_handle

from ...formula import correct_rewards, settled_status
from ...models import CodeforcesSolve, CodeforcesSync
from ...rewards import DAY, WINDOW, _accepted, _context, credit_solutions, save_solve_keys


def parse_solves(contest, day, rows):
    problems = {}
    for row in rows:
        if not re.fullmatch(r"[A-Za-z0-9]{1,16}=(?:[01]\d|2[0-3]):[0-5]\d(?::[0-5]\d)?", row):
            raise CommandError("Ожидается индекс и время принятой посылки, например A=18:30 или B2=18:42:05.")
        index, clock = row.split("=")
        problem = f"{contest}/{index.upper()}"
        instant = datetime.combine(day, time.fromisoformat(clock), GAME_ZONE)
        first = int(instant.timestamp())
        # В веб-журнале часто нет секунд. Защищаем от повтора до конца указанной минуты.
        last = first + (59 if len(clock) == 5 else 0)
        earliest, latest = problems.get(problem, (first, last))
        problems[problem] = min(first, earliest), max(last, latest)
    return problems


class Command(BaseCommand):
    help = "Пересчитать награду за подтверждённые OK закрытого контеста. По умолчанию только проверка."

    def add_arguments(self, parser):
        parser.add_argument("player", type=int, help="ID игрока в лабиринте")
        parser.add_argument("handle", help="Хендл игрока в журнале Codeforces")
        parser.add_argument("contest", type=int, help="ID контеста")
        parser.add_argument("day", type=date.fromisoformat, help="Дата посылок по UTC+4, ГГГГ-ММ-ДД")
        parser.add_argument("solves", nargs="+", help="Проверенные OK за этот день, например A=18:01 B=18:15")
        parser.add_argument("--apply", action="store_true", help="Записать результат и выдать разницу")

    @transaction.atomic
    def handle(self, player, handle, contest, day, solves, apply, **options):
        if not 0 < contest < 2**63:
            raise CommandError("Неверный номер контеста.")
        problems = parse_solves(contest, day, solves)
        user, _ = _context(player)
        record = CodeforcesSync.objects.select_for_update().filter(student_id=player).first()
        if not user or not record or handle != codeforces_handle(user.username) or handle != record.handle:
            raise CommandError("Проверьте ID, хендл и последнюю синхронизацию игрока.")
        if record.pending or record.token or record.scan_day or not record.last_sync or not record.settled_day:
            raise CommandError("Дождитесь завершения ночного расчёта.")

        end = datetime.combine(record.settled_day + DAY, time.min, GAME_ZONE)
        bonus = record.bonus
        if (
            bonus.get("settled_until") != int(end.timestamp())
            or bonus.get("start") != (end - WINDOW).date().toordinal()
            or not (end - WINDOW).date() <= day < end.date()
        ):
            raise CommandError("Пересчёт возможен только за последние трое закрытых игровых суток.")
        # Группа могла смениться после ночного расчёта. Берём границу того обхода.
        if not record.member_since or min(first for first, _ in problems.values()) < record.member_since.timestamp():
            raise CommandError("Посылка раньше начала учитываемого периода.")

        saved = dict(CodeforcesSolve.objects.select_for_update().filter(
            student=user, problem__in=problems,
        ).values_list("problem", "accepted_at"))
        known = saved.copy()
        accepted = _accepted(problems, known)
        try:
            amount = correct_rewards(bonus, accepted, end)
        except ValueError as exc:
            raise CommandError(str(exc)) from exc
        state = settled_status(bonus, record.settled_day)
        if apply:
            if accepted:
                try:
                    credit_solutions(user, bonus, [(day, len(accepted), amount)], contest=contest)
                except StateConflict as exc:
                    raise CommandError(str(exc)) from exc
                record.solved += len(accepted)
                record.save(update_fields=["solved", "bonus"])
            save_solve_keys(user, saved, known, end)

        mode = "Применено" if apply else "Предпросмотр"
        self.stdout.write(
            f"{mode} · {handle} · {day} · контест {contest} · задач +{len(accepted)} · "
            f"шагов +{amount} · баллов +{amount} · серия {state['streak']} · рекорд {state['record_days']}"
        )
