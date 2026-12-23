"""Общие монстры одного назначения карты. Сама схема лабиринта не меняется."""

from collections import deque
from datetime import datetime
from math import isqrt
from random import choice
from typing import Any

from catalog.models import MonsterIntelligence, MonsterKind, MonsterTemplate
from maze.models import Maze, ObjectType

from .doors import door_between
from .game_rules import DOWN_EXIT, LEFT_EXIT, RIGHT_EXIT, UP_EXIT, exit_mask, midnight
from .models import Assignment, Progress


def prepare_day(assignment: Assignment, now: datetime) -> None:
    """Смена суток видна и при простом чтении карты, без фонового задания."""
    today = midnight(now).date()
    if assignment.slain_on == today:
        return
    assignment.slain_on = today
    if not assignment.slain:
        return
    # Живой патруль, в том числе в бою, мог занять точку возрождения.
    # Даём вернувшемуся монстру ближайшую свободную клетку в его радиусе.
    occupied = {state["at"] for state in assignment.patrols.values()}
    displaced = set(assignment.slain) & occupied
    assignment.slain = []
    if not displaced:
        return
    maze = assignment.maze
    homes = {o["index"]: o["monster_id"] for o in maze.placements if o.get("monster_id")}
    occupied.update(location(assignment, home) for home in homes if home not in displaced)
    paths = Passages(maze, {o["index"] for o in maze.placements if not o.get("monster_id")})
    radii = dict(MonsterTemplate.objects.filter(
        pk__in=[homes[h] for h in displaced],
    ).values_list("pk", "radius"))
    for home in sorted(displaced):
        cell = paths.free_spawn(home, radii.get(homes[home], 0), occupied)
        if cell is None:
            # Весь радиус занят. Повторим после освобождения клетки.
            assignment.slain.append(home)
            continue
        occupied.add(cell)
        assignment.patrols[str(home)] = {"at": cell, "seen": {str(cell): assignment.patrol_turn}}
    if assignment.slain:
        assignment.slain_on = None


def location(assignment: Assignment, home: int) -> int:
    return assignment.patrols.get(str(home), {}).get("at", home)


def footprints(assignment: Assignment, position: int) -> list[dict[str, Any]]:
    """Видим только следы на своём полу. Ни имя, ни позиция патруля не выдаются."""
    directions = {}
    width = assignment.maze.width
    for patrol in assignment.patrols.values():
        for age, (origin, target) in enumerate(reversed(patrol.get("tracks", [])), 1):
            if origin != position:
                continue
            delta = target - origin
            direction = {1: "RIGHT", -1: "LEFT", width: "UP", -width: "DOWN"}.get(delta)
            if direction:
                directions[direction] = min(age, directions.get(direction, age))
            break
    return [{"direction": direction, "age": age} for direction, age in sorted(directions.items())]


def object_at_player(maze: Maze, progress: Progress) -> dict[str, Any] | None:
    assignment = progress.assignment
    slain = set(assignment.slain)
    for obj in maze.placements:
        home = obj["index"]
        if obj.get("monster_id"):
            if home not in slain and location(assignment, home) == progress.position:
                return obj
        elif home == progress.position and home not in progress.cleared:
            return obj
    return None


def mark_victory(assignment: Assignment, home: int, now: datetime) -> None:
    assignment.patrols.pop(str(home), None)
    if assignment.slain_on is None:
        # Победа могла освободить последнее место для ожидавшего патруля.
        prepare_day(assignment, now)
        assignment.slain_on = midnight(now).date()
    assignment.slain.append(home)
    if home in assignment.revealed_mimics:
        assignment.revealed_mimics.remove(home)
    assignment.save(update_fields=["patrols", "slain", "slain_on", "revealed_mimics"])


def _resize_patrols(
    assignment: Assignment, homes: dict[int, int], templates: dict[int, MonsterTemplate], protected: set[int],
) -> None:
    """После сужения зоны возвращаем патруль к началу, не сдвигая участников боя."""
    patrols = assignment.patrols
    if not patrols:
        return
    by_position = {state["at"]: int(key) for key, state in patrols.items()}
    for key, state in list(patrols.items()):
        home = int(key)
        template = templates.get(homes.get(home))
        if not template or template.radius >= state.get("radius", 0):
            continue
        reset = set()
        # При пересечении зон исходная клетка может быть занята другим патрулём.
        while home not in reset and home not in protected and location(assignment, home) not in protected:
            reset.add(home)
            if home not in by_position or by_position[home] in reset:
                for start in reset:
                    by_position.pop(location(assignment, start), None)
                    patrols.pop(str(start), None)
                break
            home = by_position[home]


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
                if mask & flag and cell + offset not in self.safe and not door_between(self.maze, cell, cell + offset)
            )
        return self.links[cell]

    def free_spawn(self, home: int, radius: int, occupied: set[int]) -> int | None:
        seen = {home}
        frontier = {home}
        for _ in range(radius):
            frontier = {n for i in frontier for n in self.neighbors(i) if n not in seen}
            available = frontier - occupied
            if available:
                return min(available)
            if not frontier:
                break
            seen.update(frontier)
        return None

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


def advance(
    maze: Maze, progress: Progress, *, bystanders: set[int] | None = None, fights: set[int] | None = None,
) -> bool:
    """Каждый шаг группы даёт свободным патрулям не более одного перехода."""
    assignment = progress.assignment
    assignment.patrol_turn += 1
    homes = {row["index"]: row["monster_id"] for row in maze.placements if row.get("monster_id")}
    if not homes:
        return False
    templates = MonsterTemplate.objects.filter(
        pk__in=homes.values(), is_active=True, is_archived=False,
    ).only("kind", "intelligence", "radius").in_bulk()
    fights = fights or set()
    bystanders = bystanders or set()
    slain = set(assignment.slain)
    # Мимик и неподвижный противник возвращаются только на свою клетку.
    reserved = {home for home in slain if (template := templates.get(homes.get(home))) and (
        template.intelligence == MonsterIntelligence.STATIC or template.kind == MonsterKind.MIMIC
    )}
    _resize_patrols(assignment, homes, templates, fights | reserved | bystanders | {progress.position})
    safe = {
        row["index"] for row in maze.placements
        if not row.get("monster_id") and row["type"] != ObjectType.MONSTER
    }
    # Чужой ход не должен начинать бой за стоящего на месте ученика.
    occupied = bystanders | reserved | fights
    moving = []
    for home, template_id in homes.items():
        if home in slain:
            continue
        template = templates.get(template_id)
        at = location(assignment, home)
        occupied.add(at)
        if not template or template.kind == MonsterKind.MIMIC or (
            template.intelligence == MonsterIntelligence.STATIC
        ):
            safe.add(at)
        elif at != progress.position and at not in fights:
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
        state = assignment.patrols.setdefault(str(home), {"at": at, "seen": {str(home): 0}})
        state["radius"] = template.radius
        seen = state["seen"]
        # Босс учится в бою, но в лабиринте патрулирует наравне с MOBILE.
        hunting = template.intelligence == MonsterIntelligence.SMART and progress.position in zone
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
        if at not in bystanders:
            occupied.remove(at)
        occupied.add(to)
        # След стареет только при реальном шаге именно этого монстра.
        if to != at:
            length = max(1, isqrt(template.radius))
            state["tracks"] = (state.get("tracks", []) + [[at, to]])[-length:]
        state["at"] = to
        seen[str(to)] = assignment.patrol_turn
        if to == progress.position:
            caught = True
            progress.log.append("Монстр настиг тебя!" if hunting else "На пути появился монстр!")
    return caught
