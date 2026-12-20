import time
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import close_old_connections
from django.db.models import F, Q
from django.utils import timezone

from users.models import Role, User

from ...rewards import INTERVAL, cleanup, sync


class Command(BaseCommand):
    help = "Проверить решения участников групп и очистить старые отметки Codeforces."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true", help="Повторять проверку каждые пять минут.")

    def handle(self, *args, **options):
        while True:
            cleanup()
            due = timezone.now() - timedelta(minutes=5)
            students = User.objects.filter(
                Q(codeforces_sync__last_attempt__isnull=True) | Q(codeforces_sync__last_attempt__lte=due)
                | Q(codeforces_sync__pending=True),
                is_active=True, role__code=Role.Code.STUDENT, memberships__isnull=False,
            ).order_by(F("codeforces_sync__last_attempt").asc(nulls_first=True), "pk").distinct()
            for student in list(students):
                result = sync(student)
                while result["pending"]:
                    time.sleep(max(INTERVAL.total_seconds(), result["retry_after"]))
                    result = sync(student)
                if result["error"]:
                    self.stderr.write(f'Ученик {student.pk} — {result["error"]}')
            if not options["watch"]:
                return
            time.sleep(300)
            close_old_connections()
