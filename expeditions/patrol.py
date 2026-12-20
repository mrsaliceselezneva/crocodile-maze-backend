"""Живые экземпляры монстров принадлежат прохождению. Сама карта не меняется."""

from collections import deque
from random import choice
from typing import Any

from catalog.models import MonsterIntelligence, MonsterKind, MonsterTemplate
from maze.models import Maze, ObjectType

from .game_rules import DOWN_EXIT, LEFT_EXIT, RIGHT_EXIT, UP_EXIT, exit_mask
from .models import Progress


def location(progress: Progress, home: int) -> int:
    return progress.patrols.get(str(home), {}).get("at", home)


def object_at_player(maze: Maze, progress: Progress) -> dict[str, Any] | None:
    cleared = set(progress.cleared)
    return next((
        obj for obj in maze.placements
        if obj["index"] not in cleared and location(progress, obj["index"]) == progress.position
    ), None)


def _resize_patrols(
    progress: Progress, homes: dict[int, int], templates: dict[int, MonsterTemplate]
) -> None:
    """Если администратор сузил зону, начать новый обход от исходной клетки."""
    reset = []
    for key, state in progress.patrols.items():
        template = templates.get(homes[int(key)])
        if template and template.radius < state.get("radius", 0):
            reset.append(int(key))
    if not reset:
        return
    # При пересечении зон исходная клетка может быть занята другим патрулём.
    by_position = {state["at"]: int(key) for key, state in progress.patrols.items()}
    while reset:
        home = reset.pop()
        if progress.patrols.pop(str(home), None) and home in by_position:
            reset.append(by_position[home])


class Passages:
    """Общий для одного шага кэш соседей. Обходим только окрестности патрулей."""

    def __init__(self, maze: Maze, safe: set[int]):
        self.maze = maze
        self.safe = safe
        self.links: dict[int, tuple[int, ...]] = {}

    def neighbors(self, cell: int) -> tuple[int, ...]:
        if cell not in self.links:
            width = self.maze.width
            mask = exit_mask(self.maze, cell)
            offsets = ((UP_EXIT, width), (DOWN_EXIT, -width), (LEFT_EXIT, -1), (RIGHT_EXIT, 1))
            self.links[cell] = tuple(
                cell + offset for flag, offset in offsets
                if mask & flag and cell + offset not in self.safe
            )
        return self.links[cell]

    def territory(self, home: int, radius: int) -> set[int]:
        area = {home}
        frontier = {home}
        for _ in range(radius):
            frontier = {n for i in frontier for n in self.neighbors(i) if n not in area}
            if not frontier:
                break
            area.update(frontier)
        return area

    def next_step(
        self, start: int, available: set[int], seen: dict[str, int], target: int | None
    ) -> int:
        # Ищем кратчайший путь внутри зоны. Занятые клетки не считаются проходами.
        first_step = {start: start}
        queue = deque([start])
        unexplored = None
        while queue:
            cell = queue.popleft()
            for neighbor in self.neighbors(cell):
                if neighbor in first_step or neighbor not in available:
                    continue
                first_step[neighbor] = neighbor if cell == start else first_step[cell]
                if neighbor == target:
                    return first_step[neighbor]
                if unexplored is None and str(neighbor) not in seen:
                    unexplored = first_step[neighbor]
                    if target is None:
                        return unexplored
                queue.append(neighbor)
        if unexplored is not None:
            return unexplored
        # Когда все доступные клетки посещены, идём туда, где дольше всего не были.
        nearby = [i for i in self.neighbors(start) if i in available]
        return min(nearby, key=lambda i: seen[str(i)], default=start)


def advance(maze: Maze, progress: Progress) -> bool:
    """Один успешный шаг игрока даёт каждому патрулю не более одного перехода."""
    cleared = set(progress.cleared)
    homes = {
        row["index"]: row["monster_id"] for row in maze.placements
        if row.get("monster_id") and row["index"] not in cleared
    }
    if not homes:
        return False
    templates = MonsterTemplate.objects.filter(
        pk__in=set(homes.values()), is_active=True, is_archived=False,
    ).only("kind", "intelligence", "radius").in_bulk()
    _resize_patrols(progress, homes, templates)
    safe = {
        row["index"] for row in maze.placements
        if not row.get("monster_id") and row["type"] != ObjectType.MONSTER
    }
    occupied = set()
    moving = []
    for home, template_id in homes.items():
        template = templates.get(template_id)
        at = location(progress, home)
        occupied.add(at)
        if not template or template.kind == MonsterKind.MIMIC or (
            template.intelligence == MonsterIntelligence.STATIC
        ):
            safe.add(at)
        elif at != progress.position:
            moving.append((home, template, at))

    caught = False
    paths = Passages(maze, safe)
    for home, template, at in moving:
        free = [n for n in paths.neighbors(at) if n not in occupied]
        if not free:
            continue
        zone = paths.territory(home, template.radius)
        # Не копируем всё множество занятых клеток для каждого патруля.
        available = {i for i in zone if i not in occupied}
        options = [n for n in free if n in available]
        if not options:
            continue
        state = progress.patrols.setdefault(str(home), {"at": at, "seen": {str(home): 0}})
        state["radius"] = template.radius
        seen = state["seen"]
        smart = template.intelligence == MonsterIntelligence.SMART
        hunting = smart and progress.position in zone
        if hunting and progress.position in occupied:
            # Несколько преследователей могут сближаться, но бой начинает только один.
            if progress.position in paths.neighbors(at):
                continue
            available.add(progress.position)
        fresh = [n for n in options if str(n) not in seen]
        if fresh and not hunting:
            to = choice(fresh)
        else:
            to = paths.next_step(at, available, seen, progress.position if hunting else None)
        occupied.remove(at)
        occupied.add(to)
        state["at"] = to
        seen[str(to)] = progress.moves
        if to == progress.position:
            caught = True
            progress.log.append("Монстр настиг тебя!" if hunting else "На пути появился монстр!")
    return caught
