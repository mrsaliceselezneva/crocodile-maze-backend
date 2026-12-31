import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from heapq import heappop, heappush

from django.core.management.base import BaseCommand, CommandError
from django.db import InterfaceError, OperationalError, close_old_connections, connection
from django.db.backends.base.base import BaseDatabaseWrapper
from django.utils import timezone

from config.game_time import GAME_ZONE
from users.models import User

from ... import private_contests
from ...codeforces import CodeforcesError
from ...companions import daily_upkeep
from ...players import PLAYER_ROLES
from ...rewards import DAY, INTERVAL, _retry_at, sync
from ...steps import daily_steps

# Оставляем конец часа для продолжения длинных историй и повторов после ошибок.
SPREAD = timedelta(minutes=55)
WORKER_LOCK = 0x435243444C4346  # CRCDLCF, один обработчик на базу PostgreSQL


@contextmanager
def watch_lock() -> Iterator[BaseDatabaseWrapper | None]:
    # Обычное соединение Django закрывается на паузах. Сеансовая блокировка
    # живёт на отдельном соединении и освобождается даже при остановке процесса.
    session = connection.copy()
    try:
        if session.vendor == "postgresql":
            session.settings_dict["OPTIONS"]["application_name"] = "crocodile-maze-rewards"
            with session.cursor() as cursor:
                cursor.execute("SELECT pg_try_advisory_lock(%s)", [WORKER_LOCK])
                acquired = cursor.fetchone()[0]
            if not acquired:
                yield None
                return
        yield session
    finally:
        session.close()


def day_start() -> datetime:
    return timezone.now().astimezone(GAME_ZONE).replace(hour=0, minute=0, second=0, microsecond=0)


def schedule(start: datetime) -> list[tuple[datetime, int]]:
    users = list(
        User.objects.filter(is_active=True, role__code__in=PLAYER_ROLES, date_joined__lt=start)
        .exclude(username="").order_by("pk")
        .values_list("pk", "codeforces_sync__settled_day")
    )
    yesterday = start.date() - DAY
    # В ранжировании участвуют и уже проверенные пользователи. Перезапуск не сдвинет
    # сроки остальных, просроченные запросы подхватим сразу с общим лимитом.
    return [
        (start + SPREAD * index / len(users), pk)
        for index, (pk, settled) in enumerate(users)
        if not settled or settled < yesterday
    ]


def pause(seconds: float) -> None:
    close_old_connections()
    time.sleep(min(300, seconds))
    close_old_connections()


class Command(BaseCommand):
    help = "Ежедневные шаги за ловкость, начисления Codeforces и восстановление пропущенных дней."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--watch", action="store_true", help="Вести очередь автоматически и ждать следующей ночи.")
        mode.add_argument(
            "--check-private", action="store_true",
            help="Проверить доступ к закрытым контестам за трое суток без начисления наград.",
        )

    def handle(self, *args, **options):
        if options.get("check_private"):
            try:
                auth = private_contests.credentials()
                if not auth:
                    raise CommandError("Не задан файл ключа организатора Codeforces.")
                ids = list(User.objects.filter(is_active=True, role__code__in=PLAYER_ROLES).values_list("pk", flat=True))
                count, rows = private_contests.collect(auth, ids, day_start(), pause, check_days=3)
            except CodeforcesError as exc:
                raise CommandError(str(exc)) from exc
            self.stdout.write(
                f"Контестов проверено {count}, игроков с OK {len(rows)}, "
                f"принятых посылок {sum(map(len, rows.values()))}. Балансы не менялись."
            )
            return
        if not options["watch"]:
            self.run_day(day_start(), watch=False)
            return
        while True:
            try:
                with watch_lock() as session:
                    if session is not None:
                        self.stdout.write("Автоматическая проверка Codeforces запущена.")
                        self.watch(session)
            except (OperationalError, InterfaceError):
                self.stderr.write("Нет связи с БД. Повтор через 30 секунд.")
            # В том числе после остановки другого веб-процесса, который вёл очередь.
            pause(30)

    def watch(self, session: BaseDatabaseWrapper) -> None:
        while True:
            start = day_start()
            self.run_day(start, watch=True, session=session)
            # После сна время может перескочить сразу через несколько полуночей.
            # Перестраиваем очередь на фактическую дату, не ждём ещё одну ночь.
            tomorrow = start + DAY
            while (wait := (tomorrow - timezone.now()).total_seconds()) > 0:
                pause(wait)
                if not session.is_usable():
                    raise OperationalError("Соединение с блокировкой закрыто.")

    def run_day(self, start: datetime, watch: bool, *, session: BaseDatabaseWrapper | None = None) -> None:
        for pk in daily_steps(start.date()):
            self.stderr.write(f"Игрок {pk} — не удалось начислить шаги за ловкость, баланс переполнен.")
        daily_upkeep(start)
        self.run_queue(start, watch, session=session)

    def run_queue(self, start: datetime, watch: bool, *, session: BaseDatabaseWrapper | None = None) -> None:
        jobs = schedule(start)
        end = start + DAY
        available = start
        if not jobs:
            return
        self.stdout.write(f"Codeforces по {(start - DAY).date()} включительно. В очереди {len(jobs)}.")
        private = None
        while timezone.now() < end:
            if session is not None and not session.is_usable():
                raise OperationalError("Соединение с блокировкой закрыто.")
            try:
                auth = private_contests.credentials()
                if auth:
                    count, private = private_contests.collect(auth, [pk for _, pk in jobs], start, pause)
                    self.stdout.write(f"Закрытых контестов проверено {count}.")
                    # Разовый запуск выходит при первом ожидании в очереди игроков.
                    # Дадим освободиться последнему слоту загрузки контестов.
                    if not watch and jobs[0][0] <= timezone.now():
                        pause(INTERVAL.total_seconds())
                break
            except CodeforcesError as exc:
                # При недоступном источнике нельзя считать день пустым и оборвать серии.
                if not watch:
                    raise CommandError(str(exc)) from exc
                self.stderr.write(f"Закрытые контесты — {exc} Повторим проверку.")
                retry = min(end, _retry_at(timezone.now()))
                while (remaining := (retry - timezone.now()).total_seconds()) > 0:
                    pause(remaining)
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
            if session is not None and not session.is_usable():
                raise OperationalError("Соединение с блокировкой закрыто.")
            _, user_id = heappop(jobs)
            result = sync(user_id, private=private)
            if result.error:
                self.stderr.write(f"Пользователь {user_id} — {result.error}")
            if result.retry_at:
                heappush(jobs, (result.retry_at, user_id))
            available = now + INTERVAL
