from django.conf import settings
from django.db import models

from catalog.models import MonsterKind, MonsterTemplate

from .limits import MAX_SIDE, MIN_SIDE


class MazeStatus(models.TextChoices):
    DRAFT = "DRAFT", "Черновик"
    READY = "READY", "Готов"
    IN_USE = "IN_USE", "Используется"


class Generation(models.TextChoices):
    MANUAL = "MANUAL", "Вручную"
    QUICK = "QUICK", "Быстрая генерация"
    FULL = "FULL", "Полная генерация"


class ObjectType(models.TextChoices):
    START = "START", "Старт"
    FINISH = "FINISH", "Финиш"
    CAMP = "CAMP", "Костёр"
    CHEST = "CHEST", "Сундук"
    MERCHANT = "MERCHANT", "Торговец"
    MONSTER = "MONSTER", "Монстр"


class Maze(models.Model):
    name = models.CharField("Название", max_length=100, blank=True, default="", db_default="")
    owner = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, editable=False,
        related_name="created_mazes", verbose_name="Создатель",
    )
    width = models.PositiveSmallIntegerField("Ширина")
    height = models.PositiveSmallIntegerField("Высота")
    status = models.CharField("Статус", max_length=6, choices=MazeStatus.choices)
    generation = models.CharField(
        "Способ создания", max_length=6, choices=Generation.choices, default=Generation.MANUAL
    )
    min_path = models.PositiveIntegerField("Путь при генерации, не менее", null=True)
    revision = models.PositiveIntegerField("Версия", default=1)
    walls = models.JSONField("Стены")
    placements = models.JSONField("Объекты")
    doors_enabled = models.BooleanField("Двери и ключи", default=False, db_default=False)
    doors = models.JSONField("Двери и места ключей", default=list, db_default=[])

    # Список карт не загружает сетки и не обходит десятки тысяч клеток на каждый запрос.
    path_length = models.PositiveIntegerField("Длина кратчайшего пути", null=True)
    camps = models.PositiveIntegerField("Костры")
    # Только старые сундуки без ID. Сундуки с мимиками учитываются в MazeMonster.
    chests = models.PositiveIntegerField("Сундуки")
    merchants = models.PositiveIntegerField("Торговцы")

    class Meta:
        verbose_name = "Лабиринт"
        verbose_name_plural = "Лабиринты"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(
                    width__range=(MIN_SIDE, MAX_SIDE), height__range=(MIN_SIDE, MAX_SIDE)
                ),
                name="maze_dimensions",
            ),
            models.CheckConstraint(
                condition=models.Q(status__in=MazeStatus.values)
                & (models.Q(status=MazeStatus.DRAFT) | models.Q(path_length__isnull=False)),
                name="maze_published_path",
            ),
        ]

    @property
    def code(self) -> str:
        return f"MZ-{self.pk:04d}"

    @property
    def regular_monsters(self) -> list["MazeMonster"]:
        return [row for row in self.monsters.all() if row.monster.kind == MonsterKind.MONSTER]

    @property
    def mimics(self) -> list["MazeMonster"]:
        return [row for row in self.monsters.all() if row.monster.kind == MonsterKind.MIMIC]


class MazeMonster(models.Model):
    """По одной ссылке на шаблон независимо от числа его экземпляров на карте."""

    maze = models.ForeignKey(Maze, on_delete=models.CASCADE, related_name="monsters")
    monster = models.ForeignKey(MonsterTemplate, on_delete=models.PROTECT)
    count = models.PositiveIntegerField("Количество")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["maze", "monster"], name="maze_monster_unique"),
        ]
