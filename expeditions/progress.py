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
    # Успешный ход — единственная операция, меняющая позицию. Его номер служит версией.
    moves = models.PositiveBigIntegerField("Сделано ходов", default=0)
    visited = models.JSONField("Посещённые клетки", default=list)
    finished_at = models.DateTimeField("Время финиша", null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["assignment", "student"], name="progress_unique_student_assignment"
            ),
        ]
