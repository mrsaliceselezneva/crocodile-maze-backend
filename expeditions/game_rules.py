from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from maze.models import Maze
from maze.services import RIGHT, TOP

# Флаги разрешённых выходов. Они не совпадают с внутренними битами стен карты.
UP_EXIT, DOWN_EXIT, LEFT_EXIT, RIGHT_EXIT = 1, 2, 4, 8
DIRECTIONS = {"UP": UP_EXIT, "DOWN": DOWN_EXIT, "LEFT": LEFT_EXIT, "RIGHT": RIGHT_EXIT}
DIRECTION_CHOICES = list(DIRECTIONS)
CAMP_ACTIONS = ("SAVE_CAMP", "SKIP_CAMP")
GAME_ZONE = ZoneInfo("Europe/Moscow")


def midnight(moment: datetime, days: int = 0) -> datetime:
    date = moment.astimezone(GAME_ZONE).date() + timedelta(days=days)
    return datetime.combine(date, time.min, tzinfo=GAME_ZONE)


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
