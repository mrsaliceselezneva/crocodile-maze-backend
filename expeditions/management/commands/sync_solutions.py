import time
from datetime import datetime, timedelta
from heapq import heappop, heappush

from django.core.management.base import BaseCommand
from django.db import OperationalError, close_old_connections
from django.utils import timezone

from config.game_time import GAME_ZONE
from users.models import Role, User

from ...rewards import DAY, INTERVAL, sync

# Оставляем конец часа для продолжения длинных историй и повторов после ошибок.
SPREAD = timedelta(minutes=55)


def schedule(start: datetime) -> list[tuple[datetime, int]]:
    students = list(
        User.objects.filter(is_active=True, role__code=Role.Code.STUDENT, date_joined__lt=start)
        .exclude(username="").order_by("pk")
        .values_list("pk", "codeforces_sync__settled_day")
    )
    yesterday = start.date() - DAY
    # В ранжировании участвуют и уже проверенные ученики. Перезапуск не сдвинет
    # сроки остальных, просроченные запросы подхватим сразу с общим лимитом.
    return [
        (start + SPREAD * index / len(students), pk)
        for index, (pk, settled) in enumerate(students)
        if not settled or settled < yesterday
    ]


def pause(seconds: float) -> None:
    close_old_connections()
    time.sleep(min(300, seconds))
    close_old_connections()


class Command(BaseCommand):
    help = "Ночные начисления Codeforces и восстановление пропущенных дней."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true", help="Вести очередь автоматически и ждать следующей ночи.")

    def handle(self, *args, **options):
        watch = options["watch"]
        while True:
            now = timezone.now().astimezone(GAME_ZONE)
            start = now.replace(hour=0, minute=0, second=0, microsecond=0)
            try:
                self.run_queue(start, watch)
            except OperationalError:
                if not watch:
                    raise
                self.stderr.write("Нет связи с БД. Повтор через 30 секунд.")
                pause(30)
                continue
            if not watch:
                return
            # После сна время может перескочить сразу через несколько полуночей.
            # Перестраиваем очередь на фактическую дату, не ждём ещё одну ночь.
            tomorrow = start + DAY
            while (wait := (tomorrow - timezone.now()).total_seconds()) > 0:
                pause(wait)

    def run_queue(self, start: datetime, watch: bool) -> None:
        jobs = schedule(start)
        end = start + DAY
        available = start
        if jobs:
            self.stdout.write(f"Codeforces по {(start - DAY).date()} включительно. В очереди {len(jobs)}.")
        while jobs:
            now = timezone.now()
            due = max(available, jobs[0][0])
            if now >= end or due >= end:
                return
            if due > now:
                if not watch:
                    return
                pause((due - now).total_seconds())
                continue
            _, student_id = heappop(jobs)
            result = sync(student_id)
            if result.error:
                self.stderr.write(f"Ученик {student_id} — {result.error}")
            if result.retry_at:
                heappush(jobs, (result.retry_at, student_id))
            available = now + INTERVAL
