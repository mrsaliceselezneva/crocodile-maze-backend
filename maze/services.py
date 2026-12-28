from collections import Counter
from typing import Any

from django.db import transaction
from django.db.models import F, Prefetch, QuerySet
from rest_framework.exceptions import ValidationError

from catalog.models import AttackEffect, MonsterAttack, MonsterKind, MonsterTemplate
from core.management_api import StateConflict

from .generator import patrol_limits
from .models import Maze, MazeMonster, MazeStatus, ObjectType
from .routes import RIGHT, TOP, place_doors, route


def shortest_path(
    width: int, height: int, walls: list[int], start: int, finish: int
) -> int | None:
    """Число шагов по сторонам клеток. Каждый проход имеет одинаковую стоимость."""
    path = route(width, walls, start, finish)
    return len(path) - 1 if path else None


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


def check_monsters(monsters: set[int], mimics: set[int], *, for_save: bool) -> dict[int, MonsterTemplate]:
    """Проверить типы и вернуть сильных противников по текущим параметрам каталога."""
    ids = monsters | mimics
    if not ids:
        return {}
    active = MonsterTemplate.objects.filter(pk__in=ids, is_active=True, is_archived=False)
    if for_save:
        # Обе группы блокируем за один запрос в порядке ID до записи всех связей.
        active = active.order_by("pk").select_for_update()
    rows = {m.pk: m for m in active.only(
        "kind", "name", "intelligence", "radius", "health", "defense", "strength", "dexterity", "intellect",
    )}
    if any(pk not in rows or rows[pk].kind != MonsterKind.MONSTER for pk in monsters):
        field = "objects" if for_save else "monsters"
        raise ValidationError({field: ["Выберите активного обычного монстра из каталога."]})
    if any(pk not in rows or rows[pk].kind != MonsterKind.MIMIC for pk in mimics):
        field = "objects" if for_save else "mimics"
        raise ValidationError({field: ["Для сундука выберите активного мимика из каталога."]})

    # У обычного монстра два действия. Опасен и один удар на 4 HP,
    # и быстрый приём на 2 HP, который можно повторить дважды.
    heavy_hits = set(MonsterAttack.objects.filter(
        monster_id__in=monsters, value__gte=2 * F("speed"),
    ).exclude(effect__in=[AttackEffect.HEAL, AttackEffect.DEFENSE]).values_list("monster_id", flat=True))
    return {
        pk: m for pk, m in rows.items() if pk in monsters and (
            m.is_boss or m.health + m.defense >= 8 or max(m.strength, m.dexterity, m.intellect) >= 5
            or pk in heavy_hits
        )
    }


def _check_strong_positions(
    width: int, walls: list[int], objects: list[dict[str, Any]], strong: dict[int, MonsterTemplate],
) -> None:
    points = {obj["type"]: obj["index"] for obj in objects}
    limits = patrol_limits(width, walls, points[ObjectType.START], points[ObjectType.FINISH])
    for obj in objects:
        monster = strong.get(obj.get("monster_id"))
        cell = obj["index"]
        if monster and monster.radius > limits[cell]:
            raise ValidationError({"objects": [
                f"Переместите «{monster.name}» из клетки {cell} ближе к финишу. "
                "До финиша должно быть меньше шагов, чем от старта. "
                f"Число шагов от старта должно быть не меньше {monster.radius + 2}."
            ]})


def with_monsters() -> QuerySet[Maze]:
    rows = MazeMonster.objects.select_related("monster").only(
        "maze_id", "count", "monster__name", "monster__kind"
    ).order_by("monster_id")
    return Maze.objects.select_related("owner").only(
        "owner__username", "owner__first_name", "owner__last_name",
        "name", "width", "height", "status", "generation", "min_path", "revision", "walls", "placements",
        "path_length", "camps", "chests", "merchants", "doors_enabled", "doors",
    ).prefetch_related(Prefetch("monsters", queryset=rows))


def check_revision(maze: Maze, revision: int) -> None:
    # До проверки представление блокирует строку до конца транзакции.
    if revision != maze.revision:
        raise StateConflict("Лабиринт уже изменён. Откройте свежую версию.")


def copy_maze(source: Maze, *, owner_id: int, name: str | None = None) -> Maze:
    """Создать черновик по сохранённой схеме под блокировкой исходной карты."""
    draft = Maze.objects.create(
        owner_id=owner_id,
        name=source.name if name is None else name,
        status=MazeStatus.DRAFT,
        width=source.width,
        height=source.height,
        generation=source.generation,
        min_path=source.min_path,
        walls=source.walls,
        placements=source.placements,
        doors_enabled=source.doors_enabled,
        doors=source.doors,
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


def _keep_doors(maze: Maze, walls: list[int], objects: list[dict]) -> bool:
    if not maze.doors or maze.walls != walls:
        return False
    # Доступность ключей зависит от проходов и концов маршрута. Пересчитываем
    # также при ручном изменении содержимого самой клетки с ключом.
    keys = {door["key"] for door in maze.doors}

    def fixed(rows: list[dict]) -> dict[int, dict]:
        return {obj["index"]: obj for obj in rows
                if obj["type"] in (ObjectType.START, ObjectType.FINISH) or obj["index"] in keys}

    return fixed(maze.placements) == fixed(objects)


@transaction.atomic
def save_maze(
    instance: Maze | None, *, objects: list[dict[str, Any]], **fields: Any
) -> Maze:
    counts = Counter(obj["type"] for obj in objects)
    monsters = Counter(obj["monster_id"] for obj in objects if obj["type"] == ObjectType.MONSTER)
    mimics = Counter(obj["monster_id"] for obj in objects if obj["type"] == ObjectType.CHEST)
    strong = check_monsters(set(monsters), set(mimics), for_save=True)
    if instance is not None:
        check_revision(instance, fields.pop("revision"))
    if strong and fields["status"] == MazeStatus.READY:
        _check_strong_positions(fields["width"], fields["walls"], objects, strong)
    if fields.get("doors_enabled", instance.doors_enabled if instance else False):
        fields["doors"] = (instance.doors if instance and _keep_doors(instance, fields["walls"], objects)
                           else place_doors(fields["width"], fields["walls"], objects))
        if fields["status"] == MazeStatus.READY and not fields["doors"]:
            raise ValidationError({"doors_enabled": [
                "Нужен короткий путь с более длинным обходом или вход в зону из нескольких клеток. "
                "До двери оставьте место для ключа. Измените проходы или отключите двери."
            ]})
    else:
        fields["doors"] = []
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
        # Не меняем поле под ногами у уже играющих сотрудников. Копия нужна
        # только при первой правке схемы, а не при старте или переименовании.
        layout = {"walls": instance.walls, "placements": instance.placements,
                  "doors": instance.doors, "path_length": instance.path_length}
        if any(fields[key] != value for key, value in layout.items()):
            instance.assignments.filter(
                private_owner__isnull=False, ended_at=None, private_layout__isnull=True,
            ).update(private_layout=layout)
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
