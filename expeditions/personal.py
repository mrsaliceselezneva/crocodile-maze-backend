"""Личная игра на доступных сотруднику картах без вступления в учебную группу."""
from django.db.models import Exists, F, OuterRef, Q, QuerySet
from rest_framework.exceptions import NotFound, PermissionDenied

from maze.models import Maze, MazeStatus
from users.models import Role, User

from .models import Assignment
from .players import PRIVATE_ROLES

PLAYABLE = (MazeStatus.READY, MazeStatus.IN_USE)


def _assigned(maze_id: OuterRef, teacher_id: int | OuterRef) -> Exists:
    return Exists(Assignment.objects.filter(
        maze_id=maze_id, group__teacher_id=teacher_id, ended_at=None,
    ))


def playable_mazes(user: User) -> QuerySet[Maze]:
    mazes = Maze.objects.filter(status__in=PLAYABLE)
    if user.role.code == Role.Code.ADMIN:
        return mazes
    if user.role.code == Role.Code.TEACHER:
        return mazes.filter(Q(owner_id=user.pk) | _assigned(OuterRef("pk"), user.pk))
    return mazes.none()


def private_access() -> Q:
    """То же ограничение для запросов к Progress, в том числе при проверке рюкзака."""
    teacher = Q(student__role__code=Role.Code.TEACHER) & (
        Q(assignment__maze__owner_id=F("student_id")) | _assigned(OuterRef("assignment__maze_id"), OuterRef("student_id"))
    )
    return Q(assignment__private_owner_id=F("student_id"), assignment__maze__status__in=PLAYABLE) & (
        Q(student__role__code=Role.Code.ADMIN) | teacher
    )


def personal_list(user: User) -> list[Assignment]:
    # До первого старта у карты только публичный номер. Чтение не создаёт назначений.
    mazes = playable_mazes(user).only("name", "width", "height", "path_length").order_by("-pk")
    started = {
        row.maze_id: row for row in user.private_games.filter(ended_at=None).annotate(
            original_path=F("private_layout__path_length"),
        ).only(
            "maze_id", "maze_code", "private_owner_id", "group_id", "won_at", "winner_id",
        )
    }
    rows = []
    for maze in mazes:
        game = started.get(maze.pk) or Assignment(private_owner=user, maze_code=maze.code)
        if game.pk and game.original_path is not None:
            maze.path_length = game.original_path
        game.maze = maze
        rows.append(game)
    return rows


def personal_game(user: User, maze_id: int, *, changing: bool = False, entering: bool = False) -> Assignment:
    mazes = playable_mazes(user)
    if entering:
        # Сериализуем первый старт с правкой схемы и повторным нажатием «Начать».
        mazes = mazes.select_for_update(no_key=True)
    maze = mazes.filter(pk=maze_id).first()
    if maze is None:
        raise NotFound("Лабиринт недоступен.")
    games = user.private_games.filter(maze=maze, ended_at=None)
    if changing:
        games = games.select_for_update()
    game = games.first()
    if changing:
        if not User.objects.select_for_update(of=("self",)).filter(
            pk=user.pk, is_active=True, role__code__in=PRIVATE_ROLES, role_id=user.role_id,
            session_version=user.session_version,
        ).exists():
            raise PermissionDenied("Доступ к игре изменился.")
        if game is None and not entering:
            raise NotFound("Сначала начните прохождение.")
    if game is None:
        game = Assignment(private_owner=user, maze=maze, maze_code=maze.code)
        if entering:
            game.save()
    if game.private_layout:
        for field in ("walls", "placements", "doors", "path_length"):
            setattr(maze, field, game.private_layout[field])
    game.maze = maze
    return game
