from typing import Any
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import BigIntegerField, Case, Exists, F, FilteredRelation, OuterRef, Prefetch, Q, When
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from catalog.models import MonsterKind, MonsterTemplate
from core.management_api import StateConflict
from maze.models import Maze, MazeStatus, ObjectType
from users.models import Role, User

from .game_rules import midnight
from .models import Assignment, Membership, Progress, StepBalance, StepGrant, StudyGroup
from .patrol import location

MAX_STEPS = 2_147_483_647


def _encounters(maze: Maze, progress: Progress) -> list[dict[str, Any]]:
    # Один и тот же шаблон может встречаться несколько раз. Победы привязаны к исходной клетке.
    cleared = set(progress.cleared)
    remaining = [
        row for row in maze.placements
        if row["type"] in (ObjectType.MONSTER, ObjectType.CHEST) and row["index"] not in cleared
    ]
    ids = {row["monster_id"] for row in remaining if row.get("monster_id")}
    kinds = dict(MonsterTemplate.objects.filter(
        pk__in=ids, is_active=True, is_archived=False,
    ).values_list("pk", "kind"))
    objects = []
    for row in remaining:
        template_id = row.get("monster_id")
        if not template_id:
            if row["type"] == ObjectType.CHEST:
                objects.append({"type": ObjectType.CHEST, "index": row["index"]})
            continue
        if template_id not in kinds:
            continue
        # Как в игре, у старых карт вид шаблона может отличаться от сохранённого типа клетки.
        kind = ObjectType.CHEST if kinds[template_id] == MonsterKind.MIMIC else ObjectType.MONSTER
        objects.append({"type": kind, "index": location(progress, row["index"]), "monster_id": template_id})
    return objects


def describe_positions(assignment: Assignment, *, student_id: int | None = None) -> dict[str, Any]:
    """Позиции всех участников и, по запросу, объекты одного личного прохождения."""
    today = midnight(timezone.now())
    closed = assignment.won_at is not None and assignment.won_at < today
    # Внутренний запрос связан с предыдущим назначением и учеником из внешнего запроса.
    finished = Progress.objects.filter(
        assignment_id=OuterRef("pk"), student_id=OuterRef(OuterRef("pk")), finished_at__isnull=False,
    )
    earlier = Assignment.objects.filter(
        ~Exists(finished), group_id=assignment.group_id, pk__lt=assignment.pk,
        ended_at__isnull=True, maze__status=MazeStatus.IN_USE,
    ).exclude(won_at__lt=today)
    students = (
        User.objects.filter(memberships__group_id=assignment.group_id)
        .select_related("avatar")
        .only(
            "username", "first_name", "last_name", "avatar__dice_type", "avatar__color",
            "avatar__accessory", "avatar__frame",
        )
        .alias(run=FilteredRelation(
            "maze_progress", condition=Q(maze_progress__assignment_id=assignment.pk),
        ))
        .annotate(
            position=F("run__position"), moves=Coalesce("run__moves", 0, output_field=BigIntegerField()),
            finished_at=F("run__finished_at"), queued=Exists(earlier),
            fighting=Q(run__pk__isnull=False, is_active=True, role__code=Role.Code.STUDENT) & ~Q(run__battle={}),
            defeated=Q(run__battle__defeated=True),
        )
        .order_by("last_name", "first_name", "username")
    )
    if student_id is not None:
        # CASE оставляет большие JSON-поля только у нужного ученика. Позиция, победы и
        # патрули читаются из одной версии строки, даже если в это время сделан ход.
        students = students.annotate(
            cleared=Case(When(pk=student_id, then=F("run__cleared"))),
            patrols=Case(When(pk=student_id, then=F("run__patrols"))),
        )
    result = {
        "group_id": assignment.group_id, "group_name": assignment.group.name,
        "maze_id": assignment.maze_id, "assignment_id": assignment.pk,
        "closed": closed, "students": students,
    }
    for student in students:
        student.locked = student.queued and student.finished_at is None
        active = student.fighting and not closed and not student.locked and student.finished_at is None
        student.respawn_pending = active and bool(student.defeated)
        student.in_battle = active and not student.respawn_pending
        if student.pk == student_id:
            progress = Progress(cleared=student.cleared or [], patrols=student.patrols or {})
            result["encounters"] = {"student_id": student_id, "objects": _encounters(assignment.maze, progress)}
    if student_id is not None and "encounters" not in result:
        raise NotFound("Ученик не входит в эту группу.")
    return result


def describe_group(group: StudyGroup) -> dict[str, Any]:
    """Администратору видны текущий состав, очередь лабиринтов и прогресс участников."""
    students = list(
        User.objects.filter(memberships__group=group)
        .select_related("avatar")
        .annotate(steps=Coalesce("step_balance__steps", 0))
        .order_by("last_name", "first_name", "username")
    )
    progress = Progress.objects.filter(student__memberships__group=group).only(
        "assignment_id", "student_id", "moves", "finished_at"
    ).order_by("student_id")
    assignments = list(
        group.assignments.filter(ended_at=None)
        .select_related("maze", "winner")
        .only("group_id", "won_at", "winner__username", "maze__width", "maze__height", "maze__path_length")
        .prefetch_related(Prefetch("progress", queryset=progress))
        .order_by("id")
    )
    return {
        "id": group.pk, "name": group.name,
        "student_count": len(students), "maze_count": len(assignments),
        "students": students, "assignments": assignments,
    }


def save_group(group: StudyGroup | None, name: str) -> StudyGroup:
    try:
        with transaction.atomic():
            if group is None:
                return StudyGroup.objects.create(name=name)
            group.name = name
            group.save(update_fields=["name"])
            return group
    except IntegrityError as exc:
        if getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None) == "study_group_unique_name":
            raise ValidationError({"name": ["Группа с таким названием уже есть."]}) from exc
        raise


def add_students(group: StudyGroup, student_ids: list[int]) -> None:
    # Строка группы уже заблокирована представлением. Проверяем весь пакет до вставки.
    students = User.objects.select_for_update(of=("self",)).filter(
        pk__in=student_ids, is_active=True, role__code=Role.Code.STUDENT
    ).order_by("pk")
    ids = set(students.values_list("pk", flat=True))
    if ids != set(student_ids):
        raise ValidationError({"student_ids": ["Добавлять можно только активных учеников."]})
    existing = group.memberships.filter(student_id__in=ids).values_list("student_id", flat=True)
    Membership.objects.bulk_create(
        [Membership(group=group, student_id=pk) for pk in ids.difference(existing)]
    )


def remove_student(group: StudyGroup, student_id: int) -> None:
    membership = get_object_or_404(group.memberships.select_for_update(), student_id=student_id)
    # Прогресс связан с назначением и учеником, а не с временной записью членства.
    membership.delete()


def assign_mazes(group: StudyGroup, maze_ids: list[int]) -> None:
    # Блокируем карты в едином порядке независимо от порядка их выбора в разных группах.
    rows = Maze.objects.select_for_update().filter(pk__in=maze_ids).only("status").order_by("pk")
    maps = {maze.pk: maze for maze in rows}
    if set(maps) != set(maze_ids) or any(m.status == MazeStatus.DRAFT for m in maps.values()):
        raise ValidationError({"maze_ids": ["Выберите готовые или уже используемые лабиринты."]})

    active = Assignment.objects.filter(maze_id__in=maze_ids, ended_at=None)
    existing = set(active.filter(group=group).values_list("maze_id", flat=True))
    ready = {pk for pk, maze in maps.items() if maze.status == MazeStatus.READY}
    # Наследуем право снять IN_USE от других назначений этой же карты. Для старого
    # IN_USE без записей в журнале нет подтверждения, что карту можно разблокировать.
    managed = ready.union(active.filter(manages_status=True).values_list("maze_id", flat=True))
    Maze.objects.filter(pk__in=ready).update(status=MazeStatus.IN_USE, revision=F("revision") + 1)
    # Последовательность прохождения задаётся ID назначения, поэтому вставляем в порядке запроса.
    Assignment.objects.bulk_create([
        Assignment(group=group, maze=maps[pk], maze_code=maps[pk].code, manages_status=pk in managed)
        for pk in maze_ids if pk not in existing
    ])


def unassign_maze(group: StudyGroup, maze_id: int) -> None:
    maze = get_object_or_404(Maze.objects.select_for_update().only("status"), pk=maze_id)
    assignment = get_object_or_404(
        group.assignments.select_for_update(), maze=maze, ended_at=None
    )
    assignment.ended_at = timezone.now()
    assignment.save(update_fields=["ended_at"])
    if (
        assignment.manages_status and maze.status == MazeStatus.IN_USE
        and not maze.assignments.filter(ended_at=None).exists()
    ):
        Maze.objects.filter(pk=maze_id).update(status=MazeStatus.READY, revision=F("revision") + 1)


def credit_steps(student: User, amount: int) -> int:
    """Вызывать внутри atomic после блокировки User, в том числе для первого начисления."""
    if type(amount) is not int or amount < 1:
        raise ValidationError({"amount": ["Укажите положительное целое число шагов."]})
    balance, _ = StepBalance.objects.select_for_update().get_or_create(student=student)
    if balance.steps + amount > MAX_STEPS:
        raise StateConflict("Превышен максимальный баланс шагов.")
    balance.steps += amount
    balance.save(update_fields=["steps"])
    return balance.steps


def grant_steps(
    group: StudyGroup, administrator: User, student_id: int, amount: int, request_id: UUID
) -> None:
    # Такой же порядок блокировок, как при ходе ученика: участие, аккаунт, баланс.
    get_object_or_404(group.memberships.select_for_update(), student_id=student_id)
    student = get_object_or_404(
        User.objects.select_for_update(of=("self",)),
        pk=student_id, is_active=True, role__code=Role.Code.STUDENT,
    )
    grant, created = StepGrant.objects.get_or_create(
        request_id=request_id,
        defaults={"group": group, "administrator": administrator, "student": student, "amount": amount},
    )
    if created:
        credit_steps(student, amount)
    elif (grant.group_id, grant.administrator_id, grant.student_id, grant.amount) != (
        group.pk, administrator.pk, student_id, amount
    ):
        raise StateConflict("Этот идентификатор уже использован для другого начисления.")
