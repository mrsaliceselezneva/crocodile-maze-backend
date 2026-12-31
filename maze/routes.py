"""Поиск пути и расстановка пар «дверь — ключ» при сохранении карты."""

from collections import deque
from collections.abc import Iterator
from functools import lru_cache
from itertools import pairwise
from random import choice, sample

RIGHT = 1
TOP = 2
SYMBOLS = ("SUN", "MOON", "LEAF")


def _neighbours(width: int, walls: list[int] | bytes, cell: int) -> Iterator[int]:
    column = cell % width
    if column + 1 < width and not walls[cell] & RIGHT:
        yield cell + 1
    if column and not walls[cell - 1] & RIGHT:
        yield cell - 1
    if cell + width < len(walls) and not walls[cell] & TOP:
        yield cell + width
    if cell >= width and not walls[cell - width] & TOP:
        yield cell - width


def distances(width: int, walls: list[int], start: int, *, blocked: int | None = None) -> list[int]:
    """Число шагов от старта, −1 для недоступных клеток, включая заблокированную."""
    steps = [-1] * len(walls)
    if start == blocked:
        return steps
    steps[start] = 0
    queue = deque([start])
    while queue:
        cell = queue.popleft()
        for neighbour in _neighbours(width, walls, cell):
            if neighbour != blocked and steps[neighbour] == -1:
                steps[neighbour] = steps[cell] + 1
                queue.append(neighbour)
    return steps


def _path(width: int, walls: list[int], start: int, to_finish: list[int]) -> list[int]:
    if to_finish[start] < 0:
        return []
    path = [start]
    while to_finish[path[-1]]:
        current = path[-1]
        path.append(next(
            cell for cell in _neighbours(width, walls, current) if to_finish[cell] == to_finish[current] - 1
        ))
    return path


def route(width: int, walls: list[int], start: int, finish: int) -> list[int]:
    return _path(width, walls, start, distances(width, walls, finish))


def _bridges(width: int, walls: list[int], start: int) -> dict[tuple[int, int], int]:
    """Размер области за каждым проходом без обхода. Итеративный DFS для длинных коридоров."""
    entered = [0] * len(walls)
    low = [0] * len(walls)
    timer = entered[start] = low[start] = 1
    stack = [(start, _neighbours(width, walls, start))]
    bridges = {}
    while stack:
        cell, neighbours = stack[-1]
        parent = stack[-2][0] if len(stack) > 1 else None
        neighbour = next(neighbours, None)
        if neighbour is None:
            stack.pop()
            if parent is not None:
                low[parent] = min(low[parent], low[cell])
                # Из поддерева нет ребра к родителю или выше.
                if low[cell] > entered[parent]:
                    bridges[parent, cell] = timer - entered[cell] + 1
        elif not entered[neighbour]:
            timer += 1
            entered[neighbour] = low[neighbour] = timer
            stack.append((neighbour, _neighbours(width, walls, neighbour)))
        elif neighbour != parent:
            low[cell] = min(low[cell], entered[neighbour])
    return bridges


def _gates(
    width: int, walls: list[int], path: list[int], from_start: list[int],
    to_finish: list[int], bridges: dict[tuple[int, int], int],
) -> list[tuple[int, int]]:
    steps = len(path) - 1
    start, finish = path[0], path[-1]
    # Если на двух соседних уровнях кратчайшего пути по одной клетке,
    # все кратчайшие маршруты проходят через одно и то же ребро.
    layers = [0] * steps + [1]
    for before, after in zip(from_start, to_finish, strict=True):
        if before >= 0 and after >= 0 and before + after == steps:
            layers[before] += 1
    choices = [
        gate for i, gate in enumerate(pairwise(path))
        if i > 0 and layers[i] == layers[i + 1] == 1
        and not (gate[1] == finish and gate in bridges)
    ]
    if choices:
        count = min(len(SYMBOLS), 1 + steps // 10, len(choices))
        return [choices[(i + 1) * len(choices) // (count + 1)] for i in range(count)]

    # Даже когда все пути к финишу равны, можно закрыть отдельную ветку.
    # За финиш игрок не идёт. У стартовой двери нужен ещё один выход к ключу.
    spare_exit = sum(cell != finish for cell in _neighbours(width, walls, start)) >= 2
    zones = [
        gate for gate, size in bridges.items()
        if size >= 2 and from_start[gate[0]] >= 0 and gate[1] != finish
        and (gate[0] != start or spare_exit)
    ]
    if zones:
        return [max(zones, key=bridges.get)]
    # У выхода со старта за ключом придётся сходить отдельно.
    if steps and layers[1] == 1 and (start, path[1]) not in bridges:
        return [(start, path[1])]
    return []


def _bypass(width: int, walls: list[int], start: int, finish: int, a: int, b: int) -> int:
    closed = walls.copy()
    closed[min(a, b)] |= RIGHT if abs(a - b) == 1 else TOP
    return distances(width, closed, start)[finish]


def place_doors(width: int, walls: list[int], objects: list[dict]) -> list[dict]:
    points = {p["type"]: p["index"] for p in objects}
    if "START" not in points or "FINISH" not in points:
        return []
    start, finish = points["START"], points["FINISH"]
    to_finish = distances(width, walls, finish)
    path = _path(width, walls, start, to_finish)
    if not path:
        return []
    from_start = distances(width, walls, start, blocked=finish)
    bridges = _bridges(width, walls, start)
    gates = _gates(width, walls, path, from_start, to_finish, bridges)
    occupied = {p["index"] for p in objects}
    used = {start, finish}
    main = set(path)
    # Один выход в соседнюю комнату за ключом и назад стоит два шага.
    # Даже со всеми такими выходами путь должен быть короче любого обхода.
    bypasses = [_bypass(width, walls, start, finish, a, b) for a, b in gates if (a, b) not in bridges]
    detours = (min(bypasses) - to_finish[start] - 1) // 2 if bypasses else 0
    doors = []
    for (a, b), symbol in zip(gates, sample(SYMBOLS, len(gates)), strict=True):
        if bypasses:
            prefix = path[:from_start[a] + 1]
            candidates = set(prefix) - used
            if detours:
                candidates.update(
                    neighbour for cell in prefix for neighbour in _neighbours(width, walls, cell)
                    if neighbour not in main and neighbour not in used
                )
        else:
            # Через мост нельзя пройти в обход. Пока он закрыт, недоступны
            # и все следующие двери по основному пути.
            before = distances(width, walls, start, blocked=b)
            candidates = {
                cell for cell, steps in enumerate(before)
                if steps > 0 and from_start[cell] > 0 and cell not in used
            }
        if not candidates:
            return []
        empty = candidates - occupied
        key = choice(tuple(empty - main or empty - {a} or empty or candidates))
        if bypasses and key not in main:
            detours -= 1
        doors.append({"a": a, "b": b, "key": key, "symbol": symbol})
        used.add(key)
    return doors


@lru_cache(maxsize=64)
def first_step(
    width: int, walls: bytes, start: int, finish: int, doors: tuple[tuple[int, int, int, bool], ...],
) -> int | None:
    """Первый шаг кратчайшего пути. Учитываем ключи, за которыми ещё предстоит сходить."""
    if start == finish:
        return None
    gates, pickups = {}, {}
    for index, (a, b, key, unlocked) in enumerate(doors):
        if not unlocked:
            bit = 1 << index
            gates[a, b] = gates[b, a] = bit
            pickups[key] = pickups.get(key, 0) | bit

    # Дверей максимум три. Один байт на клетку хранит посещения с каждым из восьми наборов ключей.
    seen = bytearray(len(walls))
    seen[start] = 1
    queue = deque([(start, 0, None)])
    while queue:
        cell, keys, first = queue.popleft()
        for target in _neighbours(width, walls, cell):
            if gates.get((cell, target), 0) & ~keys:
                continue
            held = keys | pickups.get(target, 0)
            if seen[target] & (1 << held):
                continue
            step = target if first is None else first
            if target == finish:
                return step
            seen[target] |= 1 << held
            queue.append((target, held, step))
    return None
