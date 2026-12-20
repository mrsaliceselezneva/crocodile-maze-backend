from datetime import datetime
from typing import Any

from django.db import transaction
from django.db.models import Exists, OuterRef, QuerySet
from django.utils.timezone import now as current_time
from rest_framework.exceptions import NotFound, PermissionDenied

from catalog.models import MonsterKind, MonsterTemplate
from core.management_api import StateConflict
from maze.models import Maze, MazeStatus, ObjectType
from users.models import User

from .game_rules import DIRECTIONS, destination, exit_mask, midnight
from .models import Assignment, Membership, Progress, StepBalance


def _assignments(student_id: int) -> QuerySet[Assignment]:
    return Assignment.objects.filter(
        group__memberships__student_id=student_id,
        ended_at__isnull=True,
        maze__status=MazeStatus.IN_USE,
    ).select_related("group", "maze")


def _summary(
    assignment: Assignment, progress: Progress | None, now: datetime, *, locked: bool = False
) -> dict[str, Any]:
    maze, winner = assignment.maze, assignment.winner
    closes_at = midnight(assignment.won_at, 1) if assignment.won_at else None
    return {
        "id": assignment.pk,
        "group_id": assignment.group_id,
        "group_name": assignment.group.name,
        "code": assignment.maze_code,
        "width": maze.width,
        "height": maze.height,
        "path_length": maze.path_length,
        "moves": progress.moves if progress else 0,
        "finished_at": progress.finished_at if progress else None,
        "winner": winner.username if winner else None,
        "won_at": assignment.won_at,
        "closes_at": closes_at,
        "closed": closes_at is not None and now >= closes_at,
        "locked": locked,
    }


def game_list(student_id: int) -> dict[str, Any]:
    # Для списка не загружаем сетки и историю посещённых клеток.
    assignments = list(
        _assignments(student_id).select_related("winner").defer(
            "maze__walls", "maze__placements"
        ).order_by("group_id", "pk")
    )
    progress = {
        row.assignment_id: row for row in Progress.objects.filter(
            assignment__in=assignments, student_id=student_id
        ).only("assignment_id", "moves", "finished_at")
    }
    now = current_time()
    pending: set[int] = set()
    results = []
    for assignment in assignments:
        personal = progress.get(assignment.pk)
        finished = personal is not None and personal.finished_at is not None
        summary = _summary(
            assignment, personal, now, locked=assignment.group_id in pending and not finished
        )
        results.append(summary)
        if not finished and not summary["closed"]:
            pending.add(assignment.group_id)
    steps = StepBalance.objects.filter(student_id=student_id).values_list("steps", flat=True).first()
    return {"steps": steps or 0, "results": results}


def _locked(assignment: Assignment, student_id: int, now: datetime) -> bool:
    finished = Progress.objects.filter(
        assignment_id=OuterRef("pk"), student_id=student_id, finished_at__isnull=False
    )
    # За день лидер может пройти несколько карт. Учитываем все предыдущие
    # назначения, исключая и личные финиши, и победы до начала московского дня.
    return Assignment.objects.filter(
        ~Exists(finished),
        group_id=assignment.group_id,
        pk__lt=assignment.pk,
        ended_at__isnull=True,
        maze__status=MazeStatus.IN_USE,
    ).exclude(won_at__lt=midnight(now)).exists()


def _encounter(cell: dict[str, Any] | None) -> MonsterTemplate | None:
    if not cell or not cell.get("monster_id"):
        return None
    return MonsterTemplate.objects.filter(
        pk=cell["monster_id"], is_active=True, is_archived=False
    ).select_related("drop_item").prefetch_related("attacks").first()


def _position(maze: Maze, progress: Progress | None) -> int:
    if progress:
        return progress.position
    return next(obj["index"] for obj in maze.placements if obj["type"] == ObjectType.START)


def _state(
    assignment: Assignment, progress: Progress | None, steps: int, now: datetime, event: str | None
) -> dict[str, Any]:
    maze = assignment.maze
    position = _position(maze, progress)
    visited = progress.visited if progress else [position]
    cell = next((obj for obj in maze.placements if obj["index"] == position), None)
    encounter = _encounter(cell)
    cell_type = cell["type"] if cell else "EMPTY"
    if encounter:
        # В старых схемах мимики встречаются как MONSTER. Повторяем правило редактора.
        cell_type = ObjectType.CHEST if encounter.kind == MonsterKind.MIMIC else ObjectType.MONSTER
    mask = exit_mask(maze, position)
    return {
        **_summary(assignment, progress, now),
        "steps": steps,
        "revision": progress.moves if progress else 0,
        "position": position,
        "checkpoint": progress.checkpoint if progress else None,
        "directions": [name for name, flag in DIRECTIONS.items() if mask & flag],
        "cell": cell_type,
        "visited": visited,
        "visited_exits": [exit_mask(maze, index) for index in visited],
        "encounter": encounter,
        "event": event,
    }


@transaction.atomic
def play(
    student: User, assignment_id: int, *, direction: str | None = None, revision: int | None = None
) -> dict[str, Any]:
    move = direction is not None
    assignments = _assignments(student.pk)
    if move:
        # Общая строка назначения защищает первый финиш. Победителя читаем по FK
        # после блокировки: LEFT JOIN мог видеть старую версию во время ожидания.
        assignments = assignments.select_for_update(of=("self",))
    assignment = assignments.filter(pk=assignment_id).first()
    if assignment is None:
        raise NotFound("Лабиринт недоступен.")
    if move:
        if not Membership.objects.select_for_update().filter(
            group_id=assignment.group_id, student_id=student.pk
        ).exists():
            raise NotFound("Лабиринт недоступен.")
        if not User.objects.select_for_update().filter(
            pk=student.pk, role_id=student.role_id, is_active=True, session_version=student.session_version
        ).exists():
            raise PermissionDenied("Доступ к игре изменился.")

    balances = StepBalance.objects.filter(student_id=student.pk)
    records = Progress.objects.filter(assignment=assignment, student_id=student.pk)
    if move:
        balances = balances.select_for_update()
        records = records.select_for_update()
    balance = balances.first()
    progress = records.first()
    steps = balance.steps if balance else 0
    now = current_time()
    finished = progress and progress.finished_at
    if not finished and _locked(assignment, student.pk, now):
        raise StateConflict("Сначала пройди предыдущий лабиринт группы.")
    if not move:
        return _state(assignment, progress, steps, now, None)

    if revision != (progress.moves if progress else 0):
        raise StateConflict("Этот ход уже обработан. Обнови состояние игры.")
    if finished:
        raise StateConflict("Ты уже на финише.")
    if assignment.won_at and now >= midnight(assignment.won_at, 1):
        raise StateConflict("Игра завершена.")
    if not balance or not balance.steps:
        raise StateConflict("Шагов больше нет.")
    maze = assignment.maze
    position = _position(maze, progress)
    target = destination(maze, position, direction)
    if target is None:
        raise StateConflict("В этом направлении нет прохода.")

    if progress is None:
        progress = Progress(assignment=assignment, student=student, visited=[position])
    progress.position = target
    progress.moves += 1
    if target not in progress.visited:
        progress.visited.append(target)
    event = "MOVE"
    cell = next((obj for obj in maze.placements if obj["index"] == target), None)
    if cell and cell["type"] == ObjectType.CAMP:
        progress.checkpoint = target
        event = "CAMP"
    if cell and cell["type"] == ObjectType.FINISH:
        progress.finished_at = now
        event = "FINISH"
        if assignment.won_at is None:
            assignment.winner = student
            assignment.won_at = progress.finished_at
            assignment.save(update_fields=["winner", "won_at"])
    balance.steps -= 1
    balance.save(update_fields=["steps"])
    progress.save()
    return _state(assignment, progress, balance.steps, now, event)
