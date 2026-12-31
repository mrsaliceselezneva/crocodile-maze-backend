"""Личные ключи не занимают рюкзак и действуют в пределах одного прохождения."""

from core.management_api import StateConflict
from maze.models import Maze

from .game_rules import DIRECTIONS, destination
from .models import Progress


def door_between(maze: Maze, a: int, b: int) -> str | None:
    for door in maze.doors:
        if (door["a"], door["b"]) in ((a, b), (b, a)):
            return door["symbol"]
    return None


def require_key(maze: Maze, team: list[Progress], target: int) -> None:
    symbol = door_between(maze, team[0].position, target)
    if symbol and not any(symbol in member.door_keys for member in team):
        raise StateConflict("Дверь заперта. Найди ключ с таким же рисунком.")


def collect(maze: Maze, player: Progress, target: int) -> None:
    # При совместном проходе ключ останется у каждого и после распада отряда.
    crossed = door_between(maze, player.position, target)
    for door in maze.doors:
        symbol = door["symbol"]
        if (door["key"] == target or symbol == crossed) and symbol not in player.door_keys:
            player.door_keys.append(symbol)
            player.log.append("Получен ключ от двери.")


def team_keys(player: Progress) -> set[str]:
    keys = set(player.door_keys)
    if player.squad_id:
        for other in Progress.objects.filter(squad_id=player.squad_id).values_list("door_keys", flat=True):
            keys.update(other)
    return keys


def view(maze: Maze, player: Progress) -> dict:
    if not any(player.position in (d["a"], d["b"]) for d in maze.doors):
        keys = set(player.door_keys)
    else:
        keys = team_keys(player)
    nearby = []
    for direction in DIRECTIONS:
        target = destination(maze, player.position, direction)
        if target is not None and (symbol := door_between(maze, player.position, target)):
            nearby.append({"direction": direction, "symbol": symbol, "locked": symbol not in keys})
    found = next((d["symbol"] for d in maze.doors if d["key"] == player.position), None)
    return {"keys": player.door_keys, "found": found, "doors": nearby}
