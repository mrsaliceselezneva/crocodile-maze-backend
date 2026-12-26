"""Четыре ручных лабиринта первого запуска. Координаты отсчитываются от левого нижнего угла."""
from django.core.management.base import CommandError
from django.db import transaction

from catalog.models import MonsterKind, MonsterTemplate
from catalog.starter_catalog import MONSTERS

from .models import Generation, Maze, MazeStatus, ObjectType
from .serializers import MazeCreateSerializer
from .services import RIGHT, TOP, save_maze


class Board:
    # Координаты на бумаге от (1, 1) внизу слева.
    def __init__(self, title, size):
        self.title, self.n = title, size
        self.walls = [
            (RIGHT if x < size else 0) | (TOP if y < size else 0)
            for y in range(1, size + 1) for x in range(1, size + 1)
        ]
        self.cells = {}

    def index(self, x, y):
        if not (1 <= x <= self.n and 1 <= y <= self.n):
            raise CommandError(f"«{self.title}». Координаты {x}, {y} за пределами карты.")
        return (y - 1) * self.n + x - 1

    def path(self, *points):
        for (x, y), (a, b) in zip(points, points[1:]):
            if (x == a) == (y == b):
                raise CommandError(f"«{self.title}». Ошибка прохода от {(x, y)} до {(a, b)}.")
            for i in range(min(x, a), max(x, a)):
                self.walls[self.index(i, y)] &= ~RIGHT
            for j in range(min(y, b), max(y, b)):
                self.walls[self.index(x, j)] &= ~TOP

    def place(self, **sites):
        for name, points in sites.items():
            for point in points:
                i = self.index(*point)
                if i in self.cells:
                    raise CommandError(f"«{self.title}». Клетка {point} занята дважды.")
                self.cells[i] = name


def trials():
    m = Board("Тропа испытаний", 9)
    # От центрального пути отходят боковые испытания, у финиша два обхода.
    m.path((5, 1), (5, 8))
    for y in range(1, 10):
        m.path((1, y), (9, y))
    for x in (1, 9):
        for y in (1, 3, 5):
            m.path((x, y), (x, y + 1))
    for x in (1, 4, 9):
        m.path((x, 8), (x, 9))
    m.place(START=[(5, 1)], FINISH=[(5, 9)], MERCHANT=[(5, 2), (5, 6)],
            CAMP=[(5, 3), (5, 5), (5, 7)], slime=[(4, 1)], crab=[(6, 1)],
            snake=[(3, 2)], bat=[(7, 2)], jewel=[(4, 3)], chest=[(6, 3)],
            beetle=[(4, 4)], wolf=[(8, 4)], owl=[(3, 5)], gatekeeper=[(9, 9)],
            forge=[(3, 7)], frost=[(7, 7)])
    return m


def island():
    m = Board("Остров горна", 9)
    m.path((1, 1), (9, 1), (9, 9), (1, 9), (1, 2))
    for lo, hi in [(2, 8), (3, 7), (4, 6)]:
        m.path((lo, lo), (hi, lo), (hi, hi), (lo, hi), (lo, lo))
    # Радиальные переходы между кольцами. Внешний путь обходит патруль у выхода.
    m.path((3, 1), (3, 3))
    m.path((1, 3), (2, 3))
    m.path((2, 6), (3, 6))
    m.path((7, 3), (8, 3))
    m.path((8, 6), (9, 6))
    m.path((7, 7), (7, 9))
    m.path((5, 3), (5, 5), (6, 5))
    m.place(START=[(1, 1)], FINISH=[(8, 9)], MERCHANT=[(2, 1), (2, 7)],
            CAMP=[(3, 1), (5, 3), (7, 8)], slime=[(6, 1)], crab=[(8, 5)],
            bat=[(1, 6)], snake=[(5, 7)], imp=[(7, 4)], jewel=[(1, 2)], forge=[(8, 8)])
    return m


def bridges():
    m = Board("Ледяные мосты", 12)
    # Три перевала чередуются с длинными горизонтальными террасами.
    m.path((1, 1), (1, 3), (12, 3))
    m.path((2, 1), (12, 1))
    m.path((2, 2), (12, 2))
    for x in (2, 7, 10, 12):
        m.path((x, 1), (x, 2))
    for x in (4, 9, 12):
        m.path((x, 2), (x, 3))
    for x, y in ((9, 3), (3, 6), (7, 9), (10, 9)):
        m.path((x, y), (x, y + 1))
    for y in (4, 6, 7, 9, 11, 12):
        m.path((1, y), (12, y))
    for y, gap in ((5, 6), (8, 4), (10, 4)):
        m.path((1, y), (gap, y))
        m.path((gap + 1, y), (12, y))
    for y, lanes in ((4, (2, 8, 12)), (7, (1, 4, 11)), (10, (6, 12))):
        for x in lanes:
            m.path((x, y), (x, y + 2))
    for x, y in ((5, 4), (7, 7), (1, 10), (1, 11), (4, 10), (10, 10), (9, 11)):
        m.path((x, y), (x, y + 1))
    m.place(START=[(1, 1)], FINISH=[(2, 12)], MERCHANT=[(1, 2), (4, 7), (5, 11)],
            CAMP=[(1, 3), (9, 4), (3, 6), (10, 9)], slime=[(6, 3)], snake=[(11, 1)],
            bat=[(5, 1)], scorpion=[(12, 5)], beetle=[(6, 6)], wraith=[(1, 9)],
            owl=[(6, 9)], wolf=[(9, 9)], imp=[(12, 12)], satchel=[(2, 1)], icebox=[(1, 6)],
            frost=[(2, 10)])
    return m


def citadel():
    m = Board("Цитадель грозы", 16)
    # Четыре двора повёрнуты вокруг центра. Срезки по стенам охраняют патрули.
    for quarter in range(4):
        def turn(x, y):
            for _ in range(quarter):
                x, y = y, 17 - x
            return x, y

        def path(*points):
            m.path(*(turn(*xy) for xy in points))

        path((8, 1), (1, 1), (1, 8), (8, 8), (8, 2 if not quarter else 1))
        path((7, 5), (7, 2), (2, 2), (2, 7), (7, 7), (7, 6))
        path((8, 3), (7, 3))
        path((6, 1), (6, 2))
        path((1, 5), (2, 5))
        path((3, 7), (3, 8))
        path((4, 2), (4, 3))
        path((3, 3), (6, 3), (6, 4), (4, 4), (4, 5), (6, 5), (6, 6), (3, 6), (3, 3))
        path((3, 4), (4, 4))
        path((5, 5), (5, 6))
        if quarter == 1:
            path((7, 5), (8, 5))
        if quarter == 2:
            path((2, 5), (3, 5))
        if quarter == 3:
            path((6, 7), (6, 8))
        if quarter < 3:
            path((3, 8), (3, 9))
        sites = [
            dict(START=(8, 1), MERCHANT=(7, 1), CAMP=(6, 1), slime=(4, 2), wolf=(8, 6),
                 jewel=(7, 6), imp=(7, 4)),
            dict(CAMP=(8, 3), MERCHANT=(3, 8), owl=(8, 6), crab=(4, 2),
                 chest=(7, 5), scorpion=(6, 7)),
            dict(CAMP=(8, 3), beetle=(4, 2), necromancer=(8, 7), gatekeeper=(4, 5), forge=(8, 2),
                 brazier=(6, 3), bat=(7, 6)),
            dict(CAMP=(8, 3), MERCHANT=(4, 2), FINISH=(3, 8), ranger=(8, 7), thunderlord=(5, 5),
                 grimoire=(7, 6), scorpion=(7, 4), beetle=(3, 2), frost=(6, 3)),
        ][quarter]
        m.place(**{name: [turn(*xy)] for name, xy in sites.items()})
    return m


def build_maps(templates):
    """Проверить все схемы, подставив реальные номера шаблонов этой установки."""
    catalog = {}
    for template in templates:
        if not template.is_active or template.is_archived:
            continue
        if template.name in catalog:
            raise CommandError(f"В каталоге несколько противников «{template.name}».")
        catalog[template.name] = template

    plans = []
    for board in (trials(), island(), bridges(), citadel()):
        objects = []
        for index, key in sorted(board.cells.items()):
            if key in (ObjectType.START, ObjectType.FINISH, ObjectType.MERCHANT, ObjectType.CAMP):
                objects.append({"index": index, "type": key})
                continue
            expected = MONSTERS.get(key)
            template = catalog.get(expected["name"]) if expected else None
            if not template or template.kind != expected["kind"]:
                raise CommandError(f"«{board.title}». Проверьте шаблон противника {key} в каталоге.")
            kind = ObjectType.CHEST if template.kind == MonsterKind.MIMIC else ObjectType.MONSTER
            objects.append({"index": index, "type": kind, "monster_id": template.pk})

        writer = MazeCreateSerializer(data={
            "width": board.n, "height": board.n, "status": MazeStatus.READY,
            "generation": Generation.MANUAL, "walls": board.walls, "objects": objects,
        })
        if not writer.is_valid():
            raise CommandError(f"Не удалось подготовить «{board.title}». {writer.errors}")
        plans.append((board.title, writer.validated_data))
    return plans


@transaction.atomic
def install_starter_maps(owner) -> list[tuple[str, Maze]]:
    """Только для первой установки, под блокировкой init_release."""
    templates = MonsterTemplate.objects.select_for_update().filter(
        name__in=[data["name"] for data in MONSTERS.values()],
    ).order_by("pk")
    plans = build_maps(templates)
    return [(title, save_maze(None, owner=owner, **fields)) for title, fields in plans]
