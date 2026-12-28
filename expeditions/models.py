from datetime import datetime
from uuid import uuid4

from django.conf import settings
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

from maze.models import Maze

from .game_rules import midnight


class StudyGroup(models.Model):
    name = models.CharField("Название", max_length=150)
    allow_squads = models.BooleanField("Разрешить отряды", default=False, db_default=False)
    creator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, editable=False,
        related_name="created_groups", verbose_name="Создатель",
    )
    teacher = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="teaching_groups",
    )
    players = models.ManyToManyField(settings.AUTH_USER_MODEL, related_name="player_groups", blank=True)
    created_at = models.DateTimeField("Создана", auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(Lower("name"), name="study_group_unique_name"),
            models.CheckConstraint(
                condition=models.Q(name__regex=r"\S"), name="study_group_nonempty_name"
            ),
        ]


class GroupInvitation(models.Model):
    """Храним только ожидающие приглашения от конкретного учителя."""

    group = models.ForeignKey(StudyGroup, on_delete=models.CASCADE, related_name="invitations")
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="group_invitations")
    teacher = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="sent_invitations")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["group", "student"], name="group_invitation_unique_student"),
            models.CheckConstraint(
                condition=~models.Q(teacher=models.F("student")), name="group_invitation_distinct_users",
            ),
        ]


class Membership(models.Model):
    created_at = models.DateTimeField("Вступил", auto_now_add=True)
    group = models.ForeignKey(StudyGroup, on_delete=models.CASCADE, related_name="memberships")
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="memberships"
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["group", "student"], name="membership_unique_student"),
        ]


class Assignment(models.Model):
    # После удаления группы сохраняем пройденные карты с прогрессом и победителями.
    group = models.ForeignKey(StudyGroup, on_delete=models.SET_NULL, null=True, related_name="assignments")
    # У личной игры нет группы. Патрули, сундуки и торговцы принадлежат только её владельцу.
    private_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True, related_name="private_games",
    )
    # Групповое назначение задаёт расписание. Все изменения игры остаются в личной копии.
    private_source = models.ForeignKey(
        "self", on_delete=models.SET_NULL, null=True, related_name="personal_copies",
    )
    private_layout = models.JSONField("Схема личной игры до правки карты", null=True)
    # После снятия карта может быть удалена. История прохождения остаётся у группы.
    maze = models.ForeignKey(Maze, on_delete=models.SET_NULL, null=True, related_name="assignments")
    maze_code = models.CharField("Код при назначении", max_length=32)
    created_at = models.DateTimeField("Назначен", auto_now_add=True)
    ended_at = models.DateTimeField("Снят", null=True)
    # Старые версии читают и записывают это поле для одиночных побед.
    winner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="solo_won_assignments"
    )
    winners = models.ManyToManyField(
        settings.AUTH_USER_MODEL, through="AssignmentWin", related_name="won_assignments",
    )
    won_at = models.DateTimeField("Первая победа", null=True)
    extra_day = models.BooleanField("Дополнительный день после финиша", default=True, db_default=True)
    # Экземпляры монстров общие только для этого назначения, в том числе при повторе карты.
    patrols = models.JSONField("Позиции и история обхода монстров", default=dict)
    fallen_cells = models.JSONField("Клетки с останками павших", default=list, db_default=[])
    patrol_turn = models.PositiveBigIntegerField("Шагов группы", default=0)
    slain = models.JSONField("Исходные клетки побеждённых монстров", default=list)
    looted_mimics = models.JSONField("Клетки мимиков, уже отдавших оружие", default=list)
    revealed_mimics = models.JSONField("Мимики, уже раскрывшие себя", default=list, db_default=[])
    slain_on = models.DateField("День побед над монстрами", null=True)
    # Карты, уже помеченные IN_USE внешним процессом, не разблокируем автоматически.
    manages_status = models.BooleanField(default=False)

    @property
    def schedule(self) -> "Assignment":
        """Личная копия использует очередь и срок группы без записи результатов в неё."""
        return self.private_source or self

    @property
    def closes_at(self) -> datetime | None:
        if self.won_at is None:
            return None
        return midnight(self.won_at, 2 if self.extra_day else 1)

    def is_closed(self, now: datetime) -> bool:
        deadline = self.closes_at
        return deadline is not None and now >= deadline

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["group", "maze"], condition=models.Q(ended_at=None),
                name="assignment_unique_active_maze",
            ),
            models.CheckConstraint(
                condition=models.Q(ended_at__isnull=False) | models.Q(maze__isnull=False),
                name="assignment_active_has_maze",
            ),
            models.CheckConstraint(
                condition=(models.Q(ended_at__isnull=False) | models.Q(group__isnull=False)
                           | models.Q(private_owner__isnull=False)),
                name="assignment_active_has_owner",
            ),
            models.CheckConstraint(
                condition=models.Q(private_owner__isnull=True) | models.Q(
                    group__isnull=True, manages_status=False, won_at__isnull=True,
                ),
                name="assignment_private_is_solo",
            ),
            models.UniqueConstraint(
                fields=["private_owner", "private_source"],
                condition=models.Q(ended_at=None, private_owner__isnull=False),
                name="assignment_one_private_copy",
            ),
            models.CheckConstraint(
                condition=models.Q(winner=None) | models.Q(won_at__isnull=False),
                name="assignment_solo_winner_has_time",
            ),
        ]


class AssignmentWin(models.Model):
    """Личная победа сохраняется после роспуска отряда и выхода из группы."""

    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE)
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["assignment", "student"], name="assignment_unique_winner"),
        ]


class DailyShop(models.Model):
    """По одной общей витрине на клетку каждого назначения карты."""

    assignment = models.ForeignKey(Assignment, on_delete=models.CASCADE, related_name="shops")
    position = models.PositiveIntegerField("Клетка торговца")
    day = models.DateField("День торговли")
    offers = models.JSONField("Товары и остатки")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["assignment", "position"], name="unique_shop_per_cell"),
        ]


class StepBalance(models.Model):
    student = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="step_balance", primary_key=True
    )
    steps = models.PositiveIntegerField("Остаток шагов", default=0)
    movement_locked_until = models.DateTimeField("Запрет перемещения после поражения до", null=True)


class StudentStats(models.Model):
    """Характеристики ученика общие для всех его прохождений."""

    student = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="student_stats", primary_key=True,
    )
    strength = models.PositiveIntegerField("Сила", default=1)
    dexterity = models.PositiveIntegerField("Ловкость", default=1)
    dexterity_day = models.DateField("Последняя дата расчёта шагов за ловкость", null=True)
    intellect = models.PositiveIntegerField("Интеллект", default=1)
    max_health = models.PositiveIntegerField("Максимум здоровья", default=5)
    max_mana = models.PositiveIntegerField("Максимум маны", default=5)
    points = models.PositiveBigIntegerField("Баллы развития", default=0)
    revision = models.PositiveBigIntegerField("Версия характеристик", default=0)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(max_mana__gte=5), name="student_min_mana"),
            models.CheckConstraint(
                condition=models.Q(
                    strength__gte=1, dexterity__gte=1, intellect__gte=1, max_health__gte=5,
                ),
                name="student_stats_valid_levels",
            ),
        ]


class StepGrant(models.Model):
    class Resource(models.TextChoices):
        STEPS = "STEPS", "Шаги"
        COINS = "COINS", "Золото"
        POINTS = "POINTS", "Баллы развития"

    request_id = models.UUIDField("Идентификатор начисления", primary_key=True)
    group = models.ForeignKey(StudyGroup, on_delete=models.SET_NULL, null=True)
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="step_grants"
    )
    administrator = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="issued_step_grants"
    )
    resource = models.CharField("Ресурс", max_length=6, choices=Resource.choices, default=Resource.STEPS)
    amount = models.IntegerField("Изменение баланса")
    created_at = models.DateTimeField("Время начисления", auto_now_add=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=models.Q(amount__range=(-2_147_483_647, 2_147_483_647)) & ~models.Q(amount=0),
                name="step_grant_signed_amount",
            ),
            models.CheckConstraint(
                condition=models.Q(resource__in=["STEPS", "COINS", "POINTS"]), name="step_grant_valid_resource",
            ),
        ]


class AutomaticGrant(models.Model):
    """Запись выдачи в транзакции начисления. Балансы из журнала не пересчитываются."""

    class Source(models.TextChoices):
        CODEFORCES = "CODEFORCES", "Codeforces"
        VICTORY = "VICTORY", "Победа"
        START = "START", "Начало прохождения"
        DEXTERITY = "DEXTERITY", "Ловкость"

    request_id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    group = models.ForeignKey(StudyGroup, on_delete=models.SET_NULL, null=True, related_name="+")
    resource = models.CharField(max_length=6, choices=StepGrant.Resource.choices)
    amount = models.PositiveBigIntegerField("Начислено")
    source = models.CharField("Основание", max_length=10, choices=Source.choices)
    detail = models.TextField("Подробности")
    # У суммарной записи старых наград Codeforces может не быть точного времени.
    created_at = models.DateTimeField("Время начисления", default=timezone.now, null=True)

    class Meta:
        indexes = [models.Index(fields=["student", "-created_at", "-request_id"], name="automatic_grant_history")]
        constraints = [
            models.CheckConstraint(condition=models.Q(amount__gt=0), name="automatic_grant_positive"),
            models.CheckConstraint(
                condition=(
                    models.Q(source="CODEFORCES", resource__in=["STEPS", "POINTS"])
                    | models.Q(source="VICTORY", resource__in=["COINS", "POINTS"])
                    | models.Q(source__in=["START", "DEXTERITY"], resource="STEPS")
                ),
                name="automatic_grant_source_resource",
            ),
        ]


class CodeforcesSync(models.Model):
    student = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="codeforces_sync", primary_key=True
    )
    # Итоги сохраняются при очистке временных ключей задач и смене состава групп.
    solved = models.PositiveBigIntegerField("Зачтено задач за всё время", default=0)
    bonus = models.JSONField(default=dict)
    handle = models.CharField(max_length=150)
    member_since = models.DateTimeField(null=True)
    last_sync = models.DateTimeField("Завершён полный обход", null=True)
    settled_day = models.DateField("Последние рассчитанные сутки", null=True)
    scan_day = models.DateField("Сутки незавершённого обхода", null=True)
    staged = models.JSONField("Первая и последняя принятые отправки задач за сутки", default=dict)
    last_attempt = models.DateTimeField("Запрошена страница", null=True)
    offset = models.PositiveIntegerField(default=1)
    pending = models.BooleanField(default=False)
    error = models.CharField(max_length=400, blank=True)
    # Устаревший ответ не должен перезаписать результат более нового запроса.
    token = models.UUIDField(null=True)


class CodeforcesGate(models.Model):
    """Единственная строка для общего ограничения частоты запросов между процессами."""

    next_at = models.DateTimeField(null=True)


class CodeforcesSolve(models.Model):
    """Для защиты от повтора достаточно ключа задачи и времени последнего OK."""

    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="codeforces_solves"
    )
    problem = models.CharField(max_length=255)
    accepted_at = models.DateTimeField(db_index=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["student", "problem"], name="codeforces_unique_solve"),
        ]


class PilotMetric(models.Model):
    """Суточный итог. template_id указывает на каталог, никогда на экземпляр игрока."""

    day = models.DateField()
    event = models.CharField(max_length=16)
    template_id = models.PositiveBigIntegerField(default=0)
    variant = models.CharField(max_length=16, default="", blank=True)
    total = models.PositiveBigIntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["day", "event", "template_id", "variant"], name="pilot_daily_metric",
            ),
        ]


from .progress import MonsterExperience, Progress, Squad, SquadInvitation  # noqa: E402, F401
