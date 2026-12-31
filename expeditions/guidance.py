"""Личная подсказка в текущем прохождении. Клиенту отдаём только один выход."""

from datetime import datetime, timedelta

from core.management_api import StateConflict
from maze.models import Maze, ObjectType
from maze.routes import first_step

from . import magic
from .doors import team_keys
from .game_rules import DIRECTIONS, destination
from .models import Progress


def _direction(maze: Maze, player: Progress) -> str | None:
    finish = next(obj["index"] for obj in maze.placements if obj["type"] == ObjectType.FINISH)
    keys = team_keys(player) if maze.doors else set()
    doors = tuple((d["a"], d["b"], d["key"], d["symbol"] in keys) for d in maze.doors)
    step = first_step(maze.width, bytes(maze.walls), player.position, finish, doors)
    if step is None:
        return None
    return next(name for name in DIRECTIONS if destination(maze, player.position, name) == step)


def cast(maze: Maze, player: Progress, hero: dict, item_id: int, now: datetime) -> None:
    if not player.pk or player.tent_day or player.battle:
        raise StateConflict("Здесь нельзя зажечь звезду.")
    if player.guidance_until and now < player.guidance_until:
        raise StateConflict("Путеводная звезда уже горит.")
    spell = next((s for s in hero["spells"] if s["id"] == item_id and s["magic_effect"] == "GUIDANCE"), None)
    if not spell:
        raise StateConflict("Выбери Путеводную звезду из книги заклинаний.")
    if not _direction(maze, player):
        raise StateConflict("Из этой клетки нет пути к финишу.")
    magic.pay(player, hero, spell, required=True)
    player.guidance_until = now + timedelta(hours=1)
    player.log.append("Путеводная звезда указывает путь в течение часа.")


def view(maze: Maze, player: Progress, now: datetime, exits: int) -> dict | None:
    if not player.guidance_until or now >= player.guidance_until:
        return None
    direction = _direction(maze, player) if exits else None
    if direction and not exits & DIRECTIONS[direction]:
        direction = None
    return {"direction": direction, "until": player.guidance_until, "server_time": now}
