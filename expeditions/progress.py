from datetime import datetime

from django.conf import settings
from django.db import models

from .game_rules import (
    DIRECTION_CHOICES, DIRECTIONS, DOWN_EXIT, LEFT_EXIT, OPPOSITE, RIGHT_EXIT, UP_EXIT, midnight,
)


class Squad(models.Model):
    """Состав хранится на личных прохождениях, голосование общее для всей команды."""

    assignment = models.ForeignKey("expeditions.Assignment", on_delete=models.CASCADE)
    proposal = models.JSONField("Предложенный переход и подтверждения", default=dict)
    leader = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    ballots = models.JSONField("Голоса за лидера", default=dict, db_default={})
    signals = models.JSONField("Направления и пометки на текущей клетке", default=dict, db_default={})
    gift = models.JSONField("Предложение передать предмет", default=dict, db_default={})


class CompanionKind(models.TextChoices):
    SKELETON = "SKELETON", "Скелет"
    ENT = "ENT", "Энт"
    WOLF = "WOLF", "Волк"
    GOLEM = "GOLEM", "Каменный голем"
    FORGED = "FORGED", "Кованый"
    BANSHEE = "BANSHEE", "Баньши"


class Progress(models.Model):
    """Личное прохождение в рамках конкретного назначения, даже при повторе карты."""

    assignment = models.ForeignKey(
        "expeditions.Assignment", on_delete=models.CASCADE, related_name="progress"
    )
    student = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="maze_progress"
    )
    squad = models.ForeignKey(Squad, null=True, on_delete=models.SET_NULL, related_name="members")
    position = models.PositiveIntegerField("Текущая клетка")
    facing = models.CharField("Направление взгляда", max_length=5, default="UP")
    checkpoint = models.PositiveIntegerField("Сохранённый костёр", null=True)
    # Удаление участника отменяет вопрос, но не стирает пройденный путь.
    camp_membership = models.ForeignKey(
        "expeditions.Membership", on_delete=models.SET_NULL, null=True, related_name="+",
        verbose_name="Ожидается ответ у костра",
    )
    private_camp_pending = models.BooleanField("Вопрос у костра в личной игре", default=False, db_default=False)
    moves = models.PositiveBigIntegerField("Сделано ходов", default=0)
    actions = models.PositiveBigIntegerField("Действия без перемещения", default=0)
    skeleton_turns = models.PositiveSmallIntegerField("Осталось ударов скелета", default=0, db_default=0)
    companion = models.CharField(
        "Компаньон", choices=CompanionKind.choices, max_length=8, blank=True, default="", db_default="",
    )
    companion_day = models.DateField("Последний день содержания компаньона", null=True)
    forged_attack = models.PositiveIntegerField("Атака Кованого", default=0, db_default=0)
    forged_defense = models.PositiveIntegerField("Защита Кованого", default=0, db_default=0)
    banshee_saves = models.PositiveIntegerField("Спасения баньши", default=0, db_default=0)
    after_victory = models.BooleanField("Герой на месте недавней победы", default=False, db_default=False)
    wounds = models.PositiveBigIntegerField("Потерянное здоровье", default=0)
    mana_spent = models.PositiveBigIntegerField("Потраченная мана", default=0)
    tent_day = models.DateField("Дата установки палатки", null=True)
    tent_rest_day = models.DateField("Дата последнего отдыха в палатке", null=True)
    camp_day = models.DateField("День прибытия или последнего отдыха у костра", null=True)
    # Историческая отметка прежних выпадений. В игре используется Assignment.looted_mimics.
    mimic_looted = models.BooleanField(default=False)
    # Для старых сундуков без монстра. Победы над монстрами учитываются в Assignment.
    cleared = models.JSONField("Открытые клетки", default=list)
    battle = models.JSONField("Состояние боя", default=dict)
    log = models.JSONField("Последние события", default=list)
    visited = models.JSONField("Посещённые клетки", default=list)
    guidance_until = models.DateTimeField("Путеводная звезда действует до", null=True, blank=True)
    door_keys = models.JSONField("Найденные ключи от дверей", default=list, db_default=[])
    # При откате кода прежняя версия создаёт прохождения без этого поля.
    trail = models.JSONField("Последние посещения и пройденные выходы", default=list, db_default=[])
    finished_at = models.DateTimeField("Время финиша", null=True)

    def arrive(self, target: int, direction: str | None = None) -> None:
        # По одной паре [клетка, маска пройденных выходов] на клетку.
        # Порядок первых посещений в visited нужен для возврата на старт.
        path = dict(self.trail)
        path.setdefault(self.position, 0)
        exits = path.pop(target, 0)
        if direction:
            path[self.position] |= DIRECTIONS[direction]
            exits |= DIRECTIONS[OPPOSITE[direction]]
        path[target] = exits
        self.trail = list(path.items())
        self.position = target
        if target not in self.visited:
            self.visited.append(target)

    def memory(self, intellect: int, width: int) -> list[dict[str, int]]:
        # При пустом маршруте (старт или возрождение) видна только текущая клетка.
        # Маски скрывают продолжение пути за пределами памяти героя.
        recent = dict(self.trail[-(1 + intellect // 10):])
        recent.setdefault(self.position, 0)
        offsets = ((UP_EXIT, width), (DOWN_EXIT, -width), (LEFT_EXIT, -1), (RIGHT_EXIT, 1))
        return [
            {"index": cell, "path": sum(bit for bit, offset in offsets if mask & bit and cell + offset in recent)}
            for cell, mask in recent.items()
        ]

    def apply_rest(self, now: datetime, *, limit: int | None = None, mana: int | None = None) -> None:
        # Восстановление видно и без ночного процесса. При первом действии
        # после ночёвки нулевой урон сохранится вместе с результатом хода.
        today = midnight(now).date()
        # Отдельная дата отдыха не даёт повторному чтению отменить сегодняшние расходы.
        camp = self.camp_day and self.camp_day < today
        tent = self.tent_day and self.tent_day < today and self.tent_rest_day != today
        if camp or tent:
            self.wounds = 0
        if camp:
            self.camp_day = today
        if tent:
            self.tent_rest_day = today
            self.mana_spent = 0
        if not self.companion_day or self.companion_day >= today:
            return
        days = (today - self.companion_day).days
        if self.companion in (CompanionKind.SKELETON, CompanionKind.BANSHEE):
            if limit is None:
                from .stats import equipped_limits

                limit = equipped_limits(self.student_id)[0]
            daily = 1 + self.banshee_saves if self.companion == CompanionKind.BANSHEE else 1
            self.wounds += min(daily * (1 if camp or tent else days), max(0, limit - self.wounds - 1))
        elif self.companion == CompanionKind.FORGED:
            if mana is None:
                from .stats import equipped_limits

                mana = equipped_limits(self.student_id)[1]
            self.mana_spent += min(1 if tent else days, max(0, mana - self.mana_spent))
        else:
            return
        self.companion_day = today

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
            models.UniqueConstraint(
                fields=["student"], condition=~models.Q(companion=""), name="one_companion_per_student",
            ),
            models.CheckConstraint(
                condition=models.Q(facing__in=DIRECTION_CHOICES), name="progress_valid_facing"
            ),
        ]


class SquadInvitation(models.Model):
    sender = models.ForeignKey(Progress, on_delete=models.CASCADE, related_name="sent_invitations")
    recipient = models.OneToOneField(Progress, on_delete=models.CASCADE, related_name="squad_invitation")
    expires_at = models.DateTimeField()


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
