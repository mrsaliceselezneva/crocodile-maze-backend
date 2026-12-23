from datetime import datetime, time, timedelta

from django.db.models import OuterRef, Q

from config.game_time import GAME_ZONE
from maze.models import Maze, MazeStatus
from maze.services import RIGHT, TOP

# Флаги разрешённых выходов. Они не совпадают с внутренними битами стен карты.
UP_EXIT, DOWN_EXIT, LEFT_EXIT, RIGHT_EXIT = 1, 2, 4, 8
DIRECTIONS = {"UP": UP_EXIT, "DOWN": DOWN_EXIT, "LEFT": LEFT_EXIT, "RIGHT": RIGHT_EXIT}
OPPOSITE = {"UP": "DOWN", "DOWN": "UP", "LEFT": "RIGHT", "RIGHT": "LEFT"}
DIRECTION_CHOICES = list(DIRECTIONS)
SQUAD_DIRECTIONS = [*DIRECTION_CHOICES, "OPEN"]
CAMP_ACTIONS = ("SAVE_CAMP", "SKIP_CAMP")


def midnight(moment: datetime, days: int = 0) -> datetime:
    date = moment.astimezone(GAME_ZONE).date() + timedelta(days=days)
    return datetime.combine(date, time.min, tzinfo=GAME_ZONE)


def closed_assignments(now: datetime, prefix: str = "") -> Q:
    """Эквивалент Assignment.is_closed для запросов очереди и личного инвентаря."""
    before = f"{prefix}won_at__lt"
    return Q(**{before: midnight(now, -1)}) | Q(**{f"{prefix}extra_day": False, before: midnight(now)})


def earlier_open(group_id: int | OuterRef, assignment_id: int | OuterRef, now: datetime):
    """До закрытия карты очередь остаётся общей для всей группы."""
    from .models import Assignment  # Progress получает направления из этого модуля.

    return Assignment.objects.filter(
        group_id=group_id, pk__lt=assignment_id, ended_at__isnull=True, maze__status=MazeStatus.IN_USE,
    ).exclude(closed_assignments(now))


def exit_mask(maze: Maze, cell: int) -> int:
    """Стена слева хранится у левого соседа, снизу — у нижнего."""
    walls, width = maze.walls, maze.width
    result = 0
    if cell + width < len(walls) and not walls[cell] & TOP:
        result |= UP_EXIT
    if cell >= width and not walls[cell - width] & TOP:
        result |= DOWN_EXIT
    if cell % width and not walls[cell - 1] & RIGHT:
        result |= LEFT_EXIT
    if (cell + 1) % width and not walls[cell] & RIGHT:
        result |= RIGHT_EXIT
    return result


def destination(maze: Maze, cell: int, direction: str) -> int | None:
    if not exit_mask(maze, cell) & DIRECTIONS.get(direction, 0):
        return None
    return cell + {"UP": maze.width, "DOWN": -maze.width, "LEFT": -1, "RIGHT": 1}[direction]
