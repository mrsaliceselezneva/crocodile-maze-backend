"""Поиск пути и расстановка пар «дверь — ключ» при сохранении карты."""

from collections import deque
from random import choice, sample

RIGHT = 1
TOP = 2
SYMBOLS = ("SUN", "MOON", "LEAF")


def _search(width: int, walls: list[int], start: int, finish: int, *, blocked=None) -> dict[int, int]:
    # При поиске места ключа запрещаем выход за финиш. До него можно
    # дойти и без ключа, но игрок уже не сможет оттуда вернуться.
    parents = {start: start}
    queue = deque([start])
    while queue:
        cell = queue.popleft()
        if cell == finish:
            break
        column = cell % width
        neighbours = []
        if column + 1 < width and not walls[cell] & RIGHT:
            neighbours.append(cell + 1)
        if column and not walls[cell - 1] & RIGHT:
            neighbours.append(cell - 1)
        if cell + width < len(walls) and not walls[cell] & TOP:
            neighbours.append(cell + width)
        if cell >= width and not walls[cell - width] & TOP:
            neighbours.append(cell - width)
        for neighbour in neighbours:
            if neighbour in parents:
                continue
            if blocked is not None and (neighbour == finish or (cell, neighbour) in blocked):
                continue
            parents[neighbour] = cell
            queue.append(neighbour)
    return parents


def route(width: int, walls: list[int], start: int, finish: int) -> list[int]:
    parents = _search(width, walls, start, finish)
    if finish not in parents:
        return []
    path = [finish]
    while path[-1] != start:
        path.append(parents[path[-1]])
    return path[::-1]


def place_doors(width: int, walls: list[int], objects: list[dict]) -> list[dict]:
    points = {p["type"]: p["index"] for p in objects}
    if "START" not in points or "FINISH" not in points:
        return []
    start, finish = points["START"], points["FINISH"]
    path = route(width, walls, start, finish)
    if not path:
        return []
    steps = len(path) - 1
    count = min(len(SYMBOLS), 1 + steps // 10)
    # На длинном маршруте распределяем двери равномерно, оставляя
    # место для первого ключа. На петле возможен обходной путь.
    indices = [min(steps - 1, (i + 1) * len(path) // (count + 1)) for i in range(count)]
    gates = [(path[i], path[i + 1]) for i in indices]
    blocked = {(a, b) for a, b in gates} | {(b, a) for a, b in gates}
    occupied = {p["index"] for p in objects}
    used = {start, finish}
    main = set(path)
    doors = []
    for (a, b), symbol in zip(gates, sample(SYMBOLS, count), strict=True):
        # По индукции доступны все предыдущие ключи. Ищем следующий
        # при закрытых текущей и всех последующих дверях.
        candidates = set(_search(width, walls, start, finish, blocked=blocked)) - used
        if not candidates:
            return []
        empty = candidates - occupied
        key = choice(tuple(empty - main or empty or candidates))
        doors.append({"a": a, "b": b, "key": key, "symbol": symbol})
        used.add(key)
        blocked.remove((a, b))
        blocked.remove((b, a))
    return doors
