"""Генерация заготовки без доступа к каталогу и без записи в базу."""

from collections import defaultdict
from collections.abc import Mapping, Sequence
from itertools import pairwise
from random import Random

from .limits import MAX_SIDE, MIN_SIDE
from .routes import distances


class NoObjectSpace(ValueError):
    """На карте недостаточно свободных доступных клеток."""


class NoMonsterSpace(NoObjectSpace):
    """Запрошенный набор сильных противников не помещается у выхода."""


def patrol_limits(width: int, walls: list[int], start: int, finish: int) -> list[int]:
    """Для сильных монстров — допустимый радиус в каждой клетке, −1 запрещает размещение."""
    # После финиша движение невозможно. Патруль не должен доставать
    # до соседей старта, даже когда его радиус больше половины пути.
    entered = distances(width, walls, start, blocked=finish)
    remaining = distances(width, walls, finish)
    return [a - 2 if 0 < b < a else -1 for a, b in zip(entered, remaining, strict=True)]


def _place_strong(
    monsters: Sequence[Mapping[str, int]], radii: Mapping[int, int], limits: list[int], rng: Random,
) -> list[dict]:
    # Чем шире патруль, тем меньше у него вариантов. Сначала выделяем
    # клетки ему, затем расширяем выбор для меньших радиусов.
    cells = defaultdict(list)
    for cell, limit in enumerate(limits):
        if limit >= 0:
            cells[limit].append(cell)
    needed = defaultdict(list)
    for row in monsters:
        pk = row["monster_id"]
        if pk in radii:
            needed[radii[pk]].extend([pk] * row["count"])

    result = []
    available = []
    limit = len(limits) - 1
    for radius in sorted(needed, reverse=True):
        while limit >= radius:
            available.extend(cells.get(limit, ()))
            limit -= 1
        for pk in needed[radius]:
            if not available:
                raise NoMonsterSpace(
                    "У финиша не хватает клеток для сильных монстров. "
                    "Уменьшите их количество или увеличьте длину пути."
                )
            # Удаляем случайную клетку без сдвига всего списка.
            i = rng.randrange(len(available))
            available[i], available[-1] = available[-1], available[i]
            result.append({"index": available.pop(), "type": "MONSTER", "monster_id": pk})
    return result


def _open(walls: list[int], a: int, b: int) -> None:
    # Общая стена записана только у клетки слева (бит 1) или снизу (бит 2).
    walls[min(a, b)] &= ~(1 if abs(a - b) == 1 else 2)


def _grow(width: int, height: int, route: list[int], rng: Random) -> tuple[list[int], int, int]:
    """Продолжить обход в глубину из заданного пути. Возвращает стены, финиш и длину."""
    walls = [
        (1 if x + 1 < width else 0) | (2 if y + 1 < height else 0)
        for y in range(height)
        for x in range(width)
    ]
    seen = bytearray(width * height)
    seen[route[0]] = 1
    for a, b in pairwise(route):
        _open(walls, a, b)
        seen[b] = 1

    # Открываем проходы только в новые клетки. Поэтому обход строит дерево,
    # а глубина в стеке равна длине единственного пути от старта.
    stack = route.copy()
    finish, length = stack[-1], len(stack) - 1
    while stack:
        cell = stack[-1]
        x = cell % width
        choices = []
        if x > 0 and not seen[cell - 1]:
            choices.append(cell - 1)
        if x + 1 < width and not seen[cell + 1]:
            choices.append(cell + 1)
        if cell >= width and not seen[cell - width]:
            choices.append(cell - width)
        if cell + width < len(seen) and not seen[cell + width]:
            choices.append(cell + width)
        if not choices:
            stack.pop()
            continue
        target = rng.choice(choices)
        _open(walls, cell, target)
        seen[target] = 1
        stack.append(target)
        if len(stack) - 1 > length:
            finish, length = target, len(stack) - 1
    return walls, finish, length


def _long_route(width: int, height: int, rng: Random) -> list[int]:
    """Построить путь через все клетки без перебора даже для нечётных размеров."""
    # В каждом квадрате 2×2 обходим четыре клетки по часовой стрелке.
    # Присоединяем квадрат к соседу слева или снизу, меняя местами выходы
    # на общей границе. Два цикла сливаются в один, клетки не повторяются.
    successor = [0] * (width * height)
    for y in range(0, height - 1, 2):
        for x in range(0, width - 1, 2):
            a = y * width + x
            b, c, d = a + width, a + width + 1, a + 1
            successor[a], successor[b], successor[c], successor[d] = b, c, d, a

            # На нечётной стороне включаем в цикл ещё две соседние клетки
            # вдоль свободного края блока. Это сохраняет выбор точки разрыва
            # даже на узких полях шириной или высотой в две клетки.
            if x + 3 == width:
                successor[c], successor[c + 1], successor[d + 1] = c + 1, d + 1, d
            if y + 3 == height:
                successor[b], successor[b + width], successor[c + width] = b + width, c + width, c

            if x and (not y or rng.randrange(2)):
                i, j = a, b - 1
            elif y:
                i, j = d, a - width
            else:
                continue
            successor[i], successor[j] = successor[j], successor[i]

    # При двух нечётных сторонах остаётся одна угловая клетка.
    # Из неё можно войти в цикл через любого из двух соседей.
    size = width * height
    route = []
    if size % 2:
        route.append(size - 1)
        entry = rng.choice((size - 2, size - width - 1))
    else:
        entry = rng.randrange(size)
    while len(route) < size:
        route.append(entry)
        entry = successor[entry]
    if size % 2 and rng.randrange(2):
        route = [size - 1 - cell for cell in route]  # Поворот на 180°.
    return route


def place_objects(
    width: int, walls: list[int], objects: list[dict], *, rng: Random,
    camps: int, merchants: int, monsters: Sequence[Mapping[str, int]], mimics: Sequence[Mapping[str, int]],
    strong_radii: Mapping[int, int] | None, keys: Sequence[int] = (),
) -> list[dict]:
    """Вернуть только добавленные объекты, не меняя исходную сетку."""
    points = {obj["type"]: obj["index"] for obj in objects}
    start, finish = points["START"], points["FINISH"]
    occupied = {obj["index"] for obj in objects} | set(keys)
    entered = distances(width, walls, start, blocked=finish)
    free = [i for i, steps in enumerate(entered) if steps > 0 and i not in occupied]
    groups = (("MONSTER", monsters), ("CHEST", mimics))
    total = camps + merchants + sum(row["count"] for _, rows in groups for row in rows)
    if total > len(free):
        raise NoObjectSpace(f"Свободных клеток до финиша — {len(free)}. Выберите меньше объектов.")

    added = []
    if strong_radii:
        limits = patrol_limits(width, walls, start, finish)
        for cell in occupied:
            limits[cell] = -1
        added = _place_strong(monsters, strong_radii, limits, rng)
        taken = {obj["index"] for obj in added}
        free = [i for i in free if i not in taken]
    slots = iter(rng.sample(free, total - len(added)))
    for kind, count in (("CAMP", camps), ("MERCHANT", merchants)):
        added.extend({"index": next(slots), "type": kind} for _ in range(count))
    for kind, rows in groups:
        for row in rows:
            if kind == "MONSTER" and strong_radii and row["monster_id"] in strong_radii:
                continue
            added.extend(
                {"index": next(slots), "type": kind, "monster_id": row["monster_id"]}
                for _ in range(row["count"])
            )
    return added


def generate(
    width: int,
    height: int,
    min_path: int,
    camps: int = 0,
    merchants: int = 0,
    monsters: Sequence[Mapping[str, int]] = (),
    mimics: Sequence[Mapping[str, int]] = (),
    seed: int | None = None,
    *,
    strong_radii: Mapping[int, int] | None = None,
) -> dict:
    """Сгенерировать связную карту с путём не короче min_path шагов."""
    size = width * height
    if not (MIN_SIDE <= width <= MAX_SIDE and MIN_SIDE <= height <= MAX_SIDE):
        raise ValueError("Недопустимый размер поля.")
    if not 1 <= min_path < size:
        raise ValueError("Недопустимая длина пути.")
    counts = [camps, merchants, *(row["count"] for rows in (monsters, mimics) for row in rows)]
    total = sum(counts)
    if min(counts) < 0 or total > size - 2:
        raise ValueError("Недопустимое количество объектов.")

    rng = Random(seed)
    start = rng.randrange(size)
    walls, finish, length = _grow(width, height, [start], rng)
    if length < min_path:
        # Вместо повторных попыток резервируем участок нужной длины.
        # Второй обход лишь достраивает ветви и не может сократить маршрут.
        route = _long_route(width, height, rng)
        offset = rng.randrange(size - min_path)
        start = route[offset]
        walls, finish, _ = _grow(width, height, route[offset:offset + min_path + 1], rng)

    if rng.randrange(2):
        start, finish = finish, start
    objects = [{"index": start, "type": "START"}, {"index": finish, "type": "FINISH"}]
    if total:
        objects.extend(place_objects(
            width, walls, objects, rng=rng, camps=camps, merchants=merchants,
            monsters=monsters, mimics=mimics, strong_radii=strong_radii,
        ))
    return {"width": width, "height": height, "walls": walls, "objects": objects}
