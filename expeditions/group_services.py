from typing import Any
from uuid import UUID

from django.db import IntegrityError, transaction
from django.db.models import BigIntegerField, Case, Exists, F, FilteredRelation, OuterRef, Prefetch, Q, QuerySet, When
from django.db.models.functions import Coalesce
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from catalog.models import MonsterKind, MonsterTemplate
from core.management_api import StateConflict
from inventory.services import get_inventory
from maze.models import Maze, MazeStatus, ObjectType
from users.models import Role, User

from .game_rules import earlier_open, midnight
from .invitations import pending_invitations
from .models import Assignment, AssignmentWin, Membership, Progress, StepBalance, StepGrant, StudyGroup
from .patrol import location, prepare_day
from .players import PRIVATE_ROLES
from .stats import lock_stats, unspent_points
from .steps import MAX_STEPS, credit_steps

MAX_BALANCE = 2**53 - 1  # Максимальное точное целое на клиенте для полей PositiveBigIntegerField.


def _monsters(assignment: Assignment) -> list[dict[str, Any]]:
    # Шаблон может повторяться, поэтому экземпляры различаем по исходной клетке.
    slain = set(assignment.slain)
    remaining = [
        row for row in assignment.maze.placements if row.get("monster_id") and row["index"] not in slain
    ]
    kinds = dict(MonsterTemplate.objects.filter(
        pk__in={row["monster_id"] for row in remaining}, is_active=True, is_archived=False,
    ).values_list("pk", "kind"))
    objects = []
    for row in remaining:
        template_id = row["monster_id"]
        if template_id in kinds:
            kind = ObjectType.CHEST if kinds[template_id] == MonsterKind.MIMIC else ObjectType.MONSTER
            objects.append({"type": kind, "index": location(assignment, row["index"]), "monster_id": template_id})
    return objects


def describe_positions(
    assignment: Assignment, *, student_id: int | None = None, students_only: bool = False,
) -> dict[str, Any]:
    """Позиции группы и её монстров. Только обычные сундуки зависят от ученика."""
    today = midnight(timezone.now())
    prepare_day(assignment, today)
    closed = assignment.is_closed(today)
    earlier = earlier_open(assignment.group_id, assignment.pk, today)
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
            can_view_stats=Q(role__code=Role.Code.STUDENT),
            position=F("run__position"), moves=Coalesce("run__moves", 0, output_field=BigIntegerField()),
            finished_at=F("run__finished_at"), queued=Exists(earlier),
            fighting=Q(run__pk__isnull=False, is_active=True, role__code=Role.Code.STUDENT) & ~Q(run__battle={}),
            defeated=Q(run__battle__defeated=True),
        )
        .order_by("last_name", "first_name", "username")
    )
    if students_only:
        students = students.filter(role__code=Role.Code.STUDENT)
    if student_id is not None:
        students = students.annotate(cleared=Case(When(pk=student_id, then=F("run__cleared"))))
    result = {
        "group_id": assignment.group_id, "group_name": assignment.group.name,
        "maze_id": assignment.maze_id, "assignment_id": assignment.pk,
        "closed": closed, "students": students, "monsters": _monsters(assignment),
    }
    for student in students:
        student.locked = student.queued and not closed
        active = student.fighting and not closed and not student.locked and student.finished_at is None
        student.respawn_pending = active and bool(student.defeated)
        student.in_battle = active and not student.respawn_pending
        if student.pk == student_id:
            cleared = set(student.cleared or [])
            chests = [
                {"type": ObjectType.CHEST, "index": obj["index"]} for obj in assignment.maze.placements
                if obj["type"] == ObjectType.CHEST and not obj.get("monster_id") and obj["index"] not in cleared
            ]
            result["encounters"] = {"student_id": student_id, "objects": chests}
    if student_id is not None and "encounters" not in result:
        raise NotFound("Ученик не входит в эту группу.")
    return result


def load_squad_winners(assignments: list[Assignment], *, students_only: bool = False) -> None:
    """Имена первого отряда одним запросом на всю очередь. Одиночки уже загружены по FK."""
    shared = {a.pk: a for a in assignments if a.won_at and not a.winner_id}
    if not shared:
        return
    records = AssignmentWin.objects.filter(assignment_id__in=shared)
    if students_only:
        records = records.filter(student__role__code=Role.Code.STUDENT)
    for assignment in shared.values():
        assignment.winner_names = []
    for pk, name in records.order_by("student_id").values_list("assignment_id", "student__username"):
        shared[pk].winner_names.append(name)


def additional_players(group: StudyGroup) -> QuerySet[User]:
    return group.players.filter(
        is_active=True, role__code__in=PRIVATE_ROLES,
    ).exclude(pk__in=(group.creator_id, group.teacher_id)).only(
        "username", "first_name", "last_name",
    ).order_by("last_name", "first_name", "username")


def lock_player(username: str) -> User | None:
    # При смене роли и назначении учителя сначала блокируется аккаунт, затем группа.
    return User.objects.select_for_update(of=("self",), no_key=True).filter(
        username__iexact=username, is_active=True, role__code__in=PRIVATE_ROLES,
    ).only("pk").first()


def add_player(group: StudyGroup, player: User | None) -> None:
    # Сообщаем об ошибке только после проверки прав на группу. Не раскрываем роль аккаунта.
    if not player:
        raise ValidationError({"username": ["Проверьте хендл учителя или администратора."]})
    if player.pk in (group.creator_id, group.teacher_id):
        raise StateConflict("Создатель и назначенный учитель уже могут играть в этой группе.")
    group.players.add(player)


def describe_group(group: StudyGroup, *, students_only: bool = False) -> dict[str, Any]:
    """Состав, ожидающие приглашения, очередь лабиринтов и прогресс участников."""
    members = User.objects.filter(memberships__group=group)
    winner = F("winner__username")
    if students_only:
        # При смене роли исторические прохождения сохраняются, но доступны только администратору.
        members = members.filter(role__code=Role.Code.STUDENT)
        winner = Case(When(winner__role__code=Role.Code.STUDENT, then=winner))
    students = list(members.select_related("avatar").annotate(
        can_view_stats=Q(role__code=Role.Code.STUDENT),
        steps=Coalesce("step_balance__steps", 0),
        coins=Coalesce("inventory__coins", 0, output_field=BigIntegerField()),
        points=F("student_stats__points"), legacy_points=F("codeforces_sync__bonus__points"),
    ).order_by("last_name", "first_name", "username"))
    for student in students:
        student.points = unspent_points(student.points, student.legacy_points)
    progress = Progress.objects.filter(student_id__in=[student.pk for student in students]).only(
        "assignment_id", "student_id", "moves", "finished_at"
    ).order_by("student_id")
    assignments = list(
        group.assignments.filter(ended_at=None)
        .select_related("maze").annotate(winner_name=winner)
        .only("group_id", "winner_id", "won_at", "extra_day", "maze__name", "maze__width", "maze__height", "maze__path_length")
        .prefetch_related(Prefetch("progress", queryset=progress))
        .order_by("id")
    )
    for assignment in assignments:
        assignment.winner_names = [assignment.winner_name] if assignment.winner_name else []
    load_squad_winners(assignments, students_only=students_only)
    return {
        "id": group.pk, "name": group.name, "creator": group.creator, "teacher": group.teacher,
        "allow_squads": group.allow_squads,
        "players": additional_players(group),
        "invitations": pending_invitations().filter(group=group).select_related("student").only(
            "student__username", "student__first_name", "student__last_name",
        ),
        "student_count": len(students), "maze_count": len(assignments),
        "students": students, "assignments": assignments,
    }


def save_group(group: StudyGroup | None, **changes: Any) -> StudyGroup:
    try:
        with transaction.atomic():
            if group is None:
                return StudyGroup.objects.create(**changes)
            disabling_squads = group.allow_squads and changes.get("allow_squads") is False
            if "teacher" in changes and group.teacher != changes["teacher"]:
                group.invitations.all().delete()
                # После снятия назначения у бывшего учителя не должно остаться скрытого доступа.
                if changes["teacher"] is not None:
                    group.players.remove(changes["teacher"])
            for name, value in changes.items():
                setattr(group, name, value)
            group.save(update_fields=changes.keys())
            if disabling_squads:
                from .squads import disable_squads

                disable_squads(group.pk)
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
    group.invitations.filter(student_id__in=ids).delete()


def remove_student(group: StudyGroup, student_id: int, *, students_only: bool = False) -> None:
    from .squads import remove_member

    list(group.assignments.select_for_update().filter(ended_at=None).order_by("pk").values_list("pk", flat=True))
    members = group.memberships.select_for_update(of=("self",))
    if students_only:
        members = members.filter(student__role__code=Role.Code.STUDENT)
    membership = get_object_or_404(members, student_id=student_id)
    remove_member(group.pk, student_id)
    # После возвращения в группу нельзя возобновить уже отданный другому ученику бой.
    Progress.objects.filter(
        assignment__group=group, assignment__ended_at__isnull=True, student_id=student_id,
    ).exclude(battle={}).exclude(battle={"defeated": True}).update(battle={}, actions=F("actions") + 1)
    membership.delete()


def assign_mazes(group: StudyGroup, maze_ids: list[int], *, teacher_id: int | None = None) -> None:
    # Блокируем карты в едином порядке независимо от порядка их выбора в разных группах.
    rows = Maze.objects.select_for_update().filter(pk__in=maze_ids).only("status").order_by("pk")
    if teacher_id is not None:
        # Можно повторить активное назначение, даже если его сделал администратор.
        current = group.assignments.filter(ended_at=None, maze_id=OuterRef("pk"))
        rows = rows.filter(Q(owner_id=teacher_id) | Exists(current))
    maps = {maze.pk: maze for maze in rows}
    if set(maps) != set(maze_ids) or any(m.status == MazeStatus.DRAFT for m in maps.values()):
        raise ValidationError({"maze_ids": ["Выберите готовые или уже используемые лабиринты."]})

    active = Assignment.objects.filter(maze_id__in=maze_ids, ended_at=None, private_owner=None)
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


def unassign_maze(group: StudyGroup, maze_id: int | None = None) -> None:
    """Закрыть одно назначение или все перед удалением уже заблокированной группы."""
    active = group.assignments.filter(ended_at=None)
    if maze_id is not None:
        active = active.filter(maze_id=maze_id)
    managed = dict(active.values_list("maze_id", "manages_status"))
    if maze_id is not None and not managed:
        raise NotFound("Лабиринт не назначен этой группе.")
    if not managed:
        return
    # Тот же порядок блокировок карт, что при назначении сразу нескольким группам.
    locked = Maze.objects.select_for_update().filter(pk__in=managed).order_by("pk")
    ids = [pk for pk in locked.values_list("pk", flat=True) if managed[pk]]
    now = timezone.now()
    removed = list(active.order_by("pk").values_list("pk", flat=True))
    active.update(ended_at=now)
    Assignment.objects.filter(private_source_id__in=removed, ended_at=None).update(ended_at=now)
    other = Assignment.objects.filter(maze_id=OuterRef("pk"), ended_at=None, private_owner=None)
    Maze.objects.filter(~Exists(other), pk__in=ids, status=MazeStatus.IN_USE).update(
        status=MazeStatus.READY, revision=F("revision") + 1,
    )


def _lock_grant_group(group_id: int, actor: User) -> StudyGroup:
    # Как при смене роли или блокировке учителя, сначала фиксируем аккаунт, затем его группу.
    issuer = User.objects.select_for_update(of=("self",), no_key=True).filter(
        pk=actor.pk, is_active=True, session_version=actor.session_version, role_id=actor.role_id,
    ).select_related("role").only("role__code").first()
    if not issuer or issuer.role.code not in (Role.Code.TEACHER, Role.Code.ADMIN):
        raise PermissionDenied("Нет доступа к изменению баланса.")
    groups = StudyGroup.objects.select_for_update(of=("self",)).select_related("teacher", "creator")
    if issuer.role.code == Role.Code.TEACHER:
        groups = groups.filter(teacher_id=actor.pk)
    return get_object_or_404(groups, pk=group_id)


@transaction.atomic
def grant_steps(
    group: StudyGroup | int, administrator: User, student_id: int, amount: int, request_id: UUID,
    resource: str = StepGrant.Resource.STEPS,
) -> StudyGroup:
    """Записать ручную операцию вместе с изменением общего баланса ученика."""
    if resource not in StepGrant.Resource.values:
        raise ValidationError({"resource": ["Выберите шаги, золото или баллы развития."]})
    if type(amount) is not int or not 1 <= abs(amount) <= MAX_STEPS:
        raise ValidationError({"amount": ["Укажите ненулевое целое число до 2 147 483 647 по модулю."]})
    group = _lock_grant_group(group.pk if isinstance(group, StudyGroup) else group, administrator)
    # Такой же порядок блокировок, как при ходе ученика: участие, аккаунт, баланс.
    get_object_or_404(group.memberships.select_for_update(), student_id=student_id)
    student = get_object_or_404(
        User.objects.select_for_update(of=("self",)),
        pk=student_id, is_active=True, role__code=Role.Code.STUDENT,
    )
    grant, created = StepGrant.objects.get_or_create(
        request_id=request_id,
        defaults={
            "group": group, "administrator": administrator, "student": student, "amount": amount, "resource": resource,
        },
    )
    if not created:
        if (grant.group_id, grant.administrator_id, grant.student_id, grant.resource, grant.amount) != (
            group.pk, administrator.pk, student_id, resource, amount,
        ):
            raise StateConflict("Этот идентификатор уже использован для другой операции.")
        return group
    if resource == StepGrant.Resource.STEPS:
        if amount > 0:
            credit_steps(student, amount)
        elif not StepBalance.objects.filter(student=student, steps__gte=-amount).update(steps=F("steps") + amount):
            raise StateConflict("Недостаточно шагов для списания.")
    elif resource == StepGrant.Resource.COINS:
        inventory, _ = get_inventory(student_id)
        inventory.coins += amount
        if inventory.coins < 0:
            raise StateConflict("Недостаточно золота для списания.")
        if inventory.coins > MAX_BALANCE:
            raise StateConflict("Превышен максимальный баланс золота.")
        inventory.save(update_fields=["coins"])
    elif resource == StepGrant.Resource.POINTS:
        stats = lock_stats(student_id)
        stats.points += amount
        if stats.points < 0:
            raise StateConflict("Недостаточно баллов развития для списания.")
        if stats.points > MAX_BALANCE:
            raise StateConflict("Превышен максимальный баланс баллов развития.")
        stats.revision += 1
        stats.save(update_fields=["points", "revision"])
    return group
