"""Учитель, создатель и добавленные взрослые проходят карты по расписанию группы."""
from datetime import datetime

from django.db.models import Exists, F, OuterRef, Q, QuerySet
from rest_framework.exceptions import NotFound, PermissionDenied

from maze.models import MazeStatus
from users.models import Role, User

from .game_rules import closed_assignments, earlier_open
from .models import Assignment
from .players import PRIVATE_ROLES


def _sources(user_id: int | OuterRef) -> QuerySet[Assignment]:
    return Assignment.objects.filter(
        Q(group__teacher_id=user_id) | Q(group__creator_id=user_id) | Q(group__players=user_id),
        maze__status=MazeStatus.IN_USE, ended_at=None, group__isnull=False,
    )


def private_access(now: datetime) -> Q:
    """Потеря доступа и закрытие карты снимают блокировки рюкзака, боя и добычи."""
    allowed = _sources(OuterRef("student_id")).filter(
        pk=OuterRef("assignment__private_source_id"), maze_id=OuterRef("assignment__maze_id"),
    ).exclude(closed_assignments(now)).exclude(Exists(earlier_open(OuterRef("group_id"), OuterRef("pk"), now)))
    return Q(student__role__code__in=PRIVATE_ROLES, assignment__private_owner_id=F("student_id")) & Exists(allowed)


def _attach(user: User, source: Assignment, game: Assignment | None) -> Assignment:
    if game is None:
        game = Assignment(private_owner=user, maze_code=source.maze_code)
    game.private_source = source
    game.maze = source.maze
    game.can_manage = user.role.code == Role.Code.ADMIN or source.group.teacher_id == user.pk
    return game


def personal_list(user: User) -> list[Assignment]:
    # Отдельный прогресс для каждого назначения, даже если на двух курсах одна карта.
    sources = _sources(user.pk).select_related("group", "maze").only(
        "maze_code", "group__name", "group__teacher_id", "won_at", "extra_day",
        "maze__name", "maze__width", "maze__height", "maze__path_length",
    ).distinct().order_by("group_id", "pk")
    started = {
        row.private_source_id: row for row in user.private_games.filter(
            ended_at=None, private_source__isnull=False,
        ).annotate(original_path=F("private_layout__path_length")).only(
            "maze_id", "maze_code", "private_owner_id", "private_source_id", "group_id", "won_at", "winner_id",
        )
    }
    rows = []
    for source in sources:
        game = started.get(source.pk)
        if game and game.original_path is not None:
            source.maze.path_length = game.original_path
        rows.append(_attach(user, source, game))
    return rows


def personal_game(user: User, source_id: int, *, changing: bool = False, entering: bool = False) -> Assignment:
    sources = _sources(user.pk).filter(pk=source_id)
    rows = sources.select_related("maze", "group").defer(
        "patrols", "slain", "private_layout", "fallen_cells", "looted_mimics", "revealed_mimics",
    )
    # Снятие карты должно завершить и копию, если она создаётся в тот же момент.
    if entering:
        rows = rows.select_for_update(of=("self",), no_key=True)
    source = rows.first()
    if source is None:
        raise NotFound("Лабиринт недоступен.")
    games = user.private_games.filter(maze_id=source.maze_id, ended_at=None)
    if changing:
        # Блокируем личное назначение и аккаунт в том же порядке, что при удалении пользователя.
        games = games.select_for_update()
    game = games.filter(private_source=source).first()
    if changing:
        if not User.objects.select_for_update(of=("self",)).filter(
            pk=user.pk, is_active=True, role__code__in=PRIVATE_ROLES, role_id=user.role_id,
            session_version=user.session_version,
        ).exists():
            raise PermissionDenied("Доступ к игре изменился.")
        if not sources.exists():
            raise NotFound("Лабиринт недоступен.")
        if game is None and not entering:
            raise NotFound("Сначала начните прохождение.")
        if game is None:
            # Старое прохождение карты без группы привязываем только один раз.
            game = games.filter(private_source=None).first()
            if game:
                game.private_source = source
                game.save(update_fields=["private_source"])
    game = _attach(user, source, game)
    if entering and not game.pk:
        game.save()
    if game.private_layout:
        for field in ("walls", "placements", "doors", "path_length"):
            setattr(game.maze, field, game.private_layout[field])
    return game
