from django.conf import settings
from django.db import models


class Progress(models.Model):
    """Личное прохождение в рамках конкретного назначения, даже при повторе карты."""

    assignment = models.ForeignKey(
        "expeditions.Assignment", on_delete=models.CASCADE, related_name="progress"
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="maze_progress"
    )
    position = models.PositiveIntegerField("Текущая клетка")
    checkpoint = models.PositiveIntegerField("Последний костёр", null=True)
    moves = models.PositiveBigIntegerField("Сделано ходов", default=0)
    actions = models.PositiveBigIntegerField("Действия без перемещения", default=0)
    wounds = models.PositiveIntegerField("Потерянное здоровье", default=0)
    cleared = models.JSONField("Побеждённые противники по клеткам", default=list)
    # Ключом служит исходная клетка, даже если на карте несколько одинаковых монстров.
    patrols = models.JSONField("Позиции и история обхода монстров", default=dict)
    battle = models.JSONField("Состояние боя", default=dict)
    log = models.JSONField("Последние события", default=list)
    visited = models.JSONField("Посещённые клетки", default=list)
    finished_at = models.DateTimeField("Время финиша", null=True)

    @property
    def revision(self) -> int:
        # У старых прохождений версия совпадает с количеством шагов.
        return self.moves + self.actions

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["assignment", "student"], name="progress_unique_student_assignment"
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
