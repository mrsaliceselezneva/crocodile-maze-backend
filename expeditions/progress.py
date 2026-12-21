from datetime import datetime

from django.conf import settings
from django.db import models

from .game_rules import DIRECTION_CHOICES, midnight


class Progress(models.Model):
    """Личное прохождение в рамках конкретного назначения, даже при повторе карты."""

    assignment = models.ForeignKey(
        "expeditions.Assignment", on_delete=models.CASCADE, related_name="progress"
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="maze_progress"
    )
    position = models.PositiveIntegerField("Текущая клетка")
    facing = models.CharField("Направление взгляда", max_length=5, default="UP")
    checkpoint = models.PositiveIntegerField("Сохранённый костёр", null=True)
    # Удаление участника отменяет вопрос, но не стирает пройденный путь.
    camp_membership = models.ForeignKey(
        "expeditions.Membership", on_delete=models.SET_NULL, null=True, related_name="+",
        verbose_name="Ожидается ответ у костра",
    )
    moves = models.PositiveBigIntegerField("Сделано ходов", default=0)
    actions = models.PositiveBigIntegerField("Действия без перемещения", default=0)
    wounds = models.PositiveBigIntegerField("Потерянное здоровье", default=0)
    mana_spent = models.PositiveBigIntegerField("Потраченная мана", default=0)
    tent_day = models.DateField("Дата установки палатки", null=True)
    # Историческая отметка прежних выпадений. В игре используется Assignment.looted_mimics.
    mimic_looted = models.BooleanField(default=False)
    # Для старых сундуков без монстра. Победы над монстрами учитываются в Assignment.
    cleared = models.JSONField("Открытые клетки", default=list)
    battle = models.JSONField("Состояние боя", default=dict)
    log = models.JSONField("Последние события", default=list)
    visited = models.JSONField("Посещённые клетки", default=list)
    finished_at = models.DateTimeField("Время финиша", null=True)

    def apply_rest(self, now: datetime) -> None:
        # Восстановление видно и без ночного процесса. При первом действии
        # после ночёвки нулевой урон сохранится вместе с результатом хода.
        if self.tent_day and self.tent_day < midnight(now).date():
            self.wounds = 0
            self.mana_spent = 0

    @property
    def respawn_pending(self) -> bool:
        return self.battle.get("defeated", False)

    @property
    def revision(self) -> int:
        # У старых прохождений версия совпадает с количеством шагов.
        return self.moves + self.actions

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["assignment", "student"], name="progress_unique_student_assignment"
            ),
            models.CheckConstraint(
                condition=models.Q(facing__in=DIRECTION_CHOICES), name="progress_valid_facing"
            ),
        ]


class MonsterExperience(models.Model):
    """Опыт одного типа умного противника против конкретного ученика на всех картах."""

    student = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)
    monster = models.ForeignKey("catalog.MonsterTemplate", on_delete=models.CASCADE)
    attacks = models.JSONField("Порядок действий", default=list)
    scores = models.JSONField("Результативность приёмов", default=dict)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["student", "monster"], name="unique_monster_experience"),
        ]
