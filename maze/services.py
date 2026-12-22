from collections import Counter, deque
from typing import Any

from django.db import transaction
from django.db.models import Prefetch, QuerySet
from rest_framework.exceptions import ValidationError

from catalog.models import MonsterKind, MonsterTemplate
from core.management_api import StateConflict

from .models import Maze, MazeMonster, MazeStatus, ObjectType

RIGHT = 1
TOP = 2


def shortest_path(
    width: int, height: int, walls: list[int], start: int, finish: int
) -> int | None:
    """Число шагов по сторонам клеток. Каждый проход имеет одинаковую стоимость."""
    distances = [-1] * (width * height)
    distances[start] = 0
    queue = deque([start])
    while queue:
        cell = queue.popleft()
        if cell == finish:
            return distances[cell]

        # Левую и нижнюю стены хранят соседи. На краях не переходим на другую строку.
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
            if distances[neighbour] == -1:
                distances[neighbour] = distances[cell] + 1
                queue.append(neighbour)
    return None


def check_layout(
    width: int, height: int, walls: list[int], objects: list[dict[str, Any]], *, ready: bool
) -> int | None:
    """Ручной редактор и генератор проверяют проходимость по одним правилам."""
    size = width * height
    if len(walls) != size:
        raise ValidationError({"walls": ["Нужна одна маска стен на каждую клетку."]})
    if any(walls[i] & RIGHT for i in range(width - 1, size, width)) or any(
        wall & TOP for wall in walls[-width:]
    ):
        raise ValidationError({"walls": ["Внешние границы поля задаются автоматически."]})

    points: dict[str, int] = {}
    occupied = set()
    for obj in objects:
        index, kind = obj["index"], obj["type"]
        if index >= size:
            raise ValidationError({"objects": ["Объект за пределами карты."]})
        if index in occupied:
            raise ValidationError({"objects": ["В одной клетке может быть только один объект."]})
        occupied.add(index)
        if kind in (ObjectType.START, ObjectType.FINISH):
            if kind in points:
                raise ValidationError({"objects": ["Старт и финиш нельзя дублировать."]})
            points[kind] = index

    if len(points) < 2:
        if ready:
            raise ValidationError({"objects": ["Для готовой карты нужны старт и финиш."]})
        return None
    distance = shortest_path(width, height, walls, points[ObjectType.START], points[ObjectType.FINISH])
    if ready and distance is None:
        raise ValidationError({"walls": ["Между стартом и финишем нет прохода."]})
    return distance


def check_monsters(monsters: set[int], mimics: set[int], *, for_save: bool) -> None:
    ids = monsters | mimics
    if not ids:
        return
    active = MonsterTemplate.objects.filter(pk__in=ids, is_active=True, is_archived=False)
    if for_save:
        # Обе группы блокируем за один запрос в порядке ID до записи всех связей.
        active = active.order_by("pk").select_for_update()
    kinds = dict(active.values_list("pk", "kind"))
    if any(kinds.get(pk) != MonsterKind.MONSTER for pk in monsters):
        field = "objects" if for_save else "monsters"
        raise ValidationError({field: ["Выберите активного обычного монстра из каталога."]})
    if any(kinds.get(pk) != MonsterKind.MIMIC for pk in mimics):
        field = "objects" if for_save else "mimics"
        raise ValidationError({field: ["Для сундука выберите активного мимика из каталога."]})


def with_monsters() -> QuerySet[Maze]:
    rows = MazeMonster.objects.select_related("monster").only(
        "maze_id", "count", "monster__name", "monster__kind"
    ).order_by("monster_id")
    return Maze.objects.select_related("owner").only(
        "owner__username", "owner__first_name", "owner__last_name",
        "width", "height", "status", "generation", "min_path", "revision", "walls", "placements",
        "path_length", "camps", "chests", "merchants",
    ).prefetch_related(Prefetch("monsters", queryset=rows))


def check_revision(maze: Maze, revision: int) -> None:
    # До проверки представление блокирует строку до конца транзакции.
    if revision != maze.revision:
        raise StateConflict("Лабиринт уже изменён. Откройте свежую версию.")


def copy_maze(source: Maze, *, owner_id: int) -> Maze:
    """Создать черновик по сохранённой схеме под блокировкой исходной карты."""
    draft = Maze.objects.create(
        owner_id=owner_id,
        status=MazeStatus.DRAFT,
        width=source.width,
        height=source.height,
        generation=source.generation,
        min_path=source.min_path,
        walls=source.walls,
        placements=source.placements,
        path_length=source.path_length,
        camps=source.camps,
        chests=source.chests,
        merchants=source.merchants,
    )
    # Сохраняем даже архивные ссылки. При следующей правке их проверит save_maze.
    MazeMonster.objects.bulk_create([
        MazeMonster(maze=draft, monster_id=pk, count=count)
        for pk, count in source.monsters.values_list("monster_id", "count")
    ])
    return with_monsters().defer("walls", "placements").get(pk=draft.pk)


@transaction.atomic
def save_maze(
    instance: Maze | None, *, objects: list[dict[str, Any]], **fields: Any
) -> Maze:
    counts = Counter(obj["type"] for obj in objects)
    monsters = Counter(obj["monster_id"] for obj in objects if obj["type"] == ObjectType.MONSTER)
    mimics = Counter(obj["monster_id"] for obj in objects if obj["type"] == ObjectType.CHEST)
    check_monsters(set(monsters), set(mimics), for_save=True)
    fields.update(
        placements=objects,
        camps=counts[ObjectType.CAMP],
        # После проверки все сундуки привязаны к мимикам. Старых без ID больше нет.
        chests=0,
        merchants=counts[ObjectType.MERCHANT],
    )
    if instance is None:
        instance = Maze.objects.create(**fields)
    else:
        check_revision(instance, fields.pop("revision"))
        for key, value in fields.items():
            setattr(instance, key, value)
        instance.revision += 1
        instance.save()
        instance.monsters.all().delete()
    MazeMonster.objects.bulk_create(
        [MazeMonster(maze=instance, monster_id=pk, count=n) for pk, n in (monsters + mimics).items()]
    )
    # Перечитываем сводку после замены ссылок, чтобы вернуть имена одной выборкой.
    return with_monsters().get(pk=instance.pk)
