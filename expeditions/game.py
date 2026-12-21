from dataclasses import dataclass
from datetime import datetime
from math import isqrt
from typing import Any

from django.db import transaction
from django.db.models import Q, QuerySet
from django.db.models.fields.files import FieldFile
from django.utils.timezone import now as current_time
from rest_framework.exceptions import NotFound, PermissionDenied

from catalog.models import MonsterKind, MonsterTemplate
from core.management_api import StateConflict
from inventory.models import BAG
from inventory.services import active_runs, get_inventory, in_combat
from inventory.trade import active_loot, loot_offer, merchant, offered_item, resolve_loot, trade
from maze.models import Maze, MazeStatus, ObjectType
from users.models import User

from .busy import is_busy, other_players, warn_if_busy
from .combat import battle_state, engage, fight, hero, respawn
from .game_rules import CAMP_ACTIONS, DIRECTIONS, destination, earlier_open, exit_mask, midnight
from .group_services import credit_steps
from .models import Assignment, Membership, Progress, StepBalance
from .patrol import advance, mark_victory, object_at_player, prepare_day
from .pilot import PilotCounters


def _assignments(student_id: int) -> QuerySet[Assignment]:
    return Assignment.objects.filter(
        group__memberships__student_id=student_id,
        ended_at__isnull=True,
        maze__status=MazeStatus.IN_USE,
    ).select_related("group", "maze")


def _summary(
    assignment: Assignment, progress: Progress | None, now: datetime, *, locked: bool = False
) -> dict[str, Any]:
    maze, winner = assignment.maze, assignment.winner
    closes_at = midnight(assignment.won_at, 1) if assignment.won_at else None
    return {
        "id": assignment.pk,
        "group_id": assignment.group_id,
        "group_name": assignment.group.name,
        "code": assignment.maze_code,
        "width": maze.width,
        "height": maze.height,
        "path_length": maze.path_length,
        "started": progress is not None and progress.pk is not None,
        "moves": progress.moves if progress else 0,
        "finished_at": progress.finished_at if progress else None,
        "winner": winner.username if winner else None,
        "won_at": assignment.won_at,
        "closes_at": closes_at,
        "closed": closes_at is not None and now >= closes_at,
        "locked": locked,
    }


def game_list(student_id: int) -> dict[str, Any]:
    # Для списка не загружаем сетки и историю посещённых клеток.
    assignments = list(
        _assignments(student_id).select_related("winner").defer(
            "maze__walls", "maze__placements", "patrols", "slain"
        ).order_by("group_id", "pk")
    )
    progress = {
        row.assignment_id: row for row in Progress.objects.filter(
            assignment__in=assignments, student_id=student_id
        ).only("assignment_id", "moves", "finished_at", "camp_membership_id")
    }
    now = current_time()
    pending: set[int] = set()
    results = []
    camp = None
    for assignment in assignments:
        personal = progress.get(assignment.pk)
        summary = _summary(assignment, personal, now, locked=assignment.group_id in pending)
        results.append(summary)
        if not summary["closed"]:
            if personal and not personal.finished_at and personal.camp_membership_id and not summary["locked"]:
                camp = assignment.pk
            pending.add(assignment.group_id)
    steps = StepBalance.objects.filter(student_id=student_id).values_list("steps", flat=True).first()
    listing = {"steps": steps or 0, "results": results}
    if camp is not None:
        listing["camp_assignment_id"] = camp
    decision = active_loot(student_id, now).values_list("progress__assignment_id", flat=True).first()
    if decision is not None:
        listing["loot_assignment_id"] = decision
    return listing


def _locked(assignment: Assignment, now: datetime) -> bool:
    return earlier_open(assignment.group_id, assignment.pk, now).exists()


@dataclass(frozen=True)
class Cell:
    kind: str
    enemy: MonsterTemplate | None = None
    can_open: bool = False
    home: int | None = None


def _cell(
    maze: Maze, progress: Progress, *, lock: bool = False, opening: bool = False, entering: bool = False,
) -> Cell:
    obj = object_at_player(maze, progress)
    if not obj:
        return Cell("EMPTY")
    if progress.tent_day and obj.get("monster_id"):
        return Cell("EMPTY")
    if not obj.get("monster_id"):
        return Cell(obj["type"])
    templates = MonsterTemplate.objects.filter(
        pk=obj["monster_id"], is_active=True, is_archived=False
    ).select_related("drop_item").prefetch_related("attacks")
    if lock:
        templates = templates.select_for_update(of=("self",))
    monster = templates.first()
    if not monster:
        return Cell("EMPTY")
    if monster.kind == MonsterKind.MIMIC:
        # В старых схемах мимики встречаются как MONSTER. До открытия скрываем награду.
        if not progress.battle and not opening:
            return Cell(ObjectType.CHEST, can_open=True)
        return Cell(ObjectType.CHEST, monster, home=obj["index"])
    # Ученик мог остаться на точке возрождения до полуночи. Чтение состояния
    # не должно начинать новый бой или давать возможность ударить чужого противника.
    if not entering and (not progress.battle or progress.respawn_pending):
        return Cell("EMPTY")
    return Cell(ObjectType.MONSTER, monster, home=obj["index"])


def visible_image(student_id: int, assignment_id: int, item_id: int | None) -> FieldFile:
    # Не открываем ученику каталог. Изображения доступны только в текущей встрече.
    assignment = _assignments(student_id).defer("maze__walls").filter(pk=assignment_id).first()
    now = current_time()
    if not assignment or (assignment.won_at and assignment.won_at < midnight(now)) or _locked(assignment, now):
        raise NotFound()
    progress = Progress.objects.filter(assignment=assignment, student_id=student_id).first()
    if not progress:
        raise NotFound()
    progress.assignment = assignment
    prepare_day(assignment, now)
    if item_id is not None:
        loot = active_loot(student_id, now).first()
        if loot:
            if loot.progress_id == progress.pk and loot.pk == item_id:
                return loot.image
            raise NotFound()
    cell = _cell(assignment.maze, progress)
    if item_id is None and cell.enemy:
        return cell.enemy.image
    if item_id is not None and cell.kind == ObjectType.MERCHANT:
        if active_runs(student_id, now).filter(camp_membership_id__isnull=False).exists():
            raise NotFound()
        item = offered_item(progress, item_id, now)
        if item:
            return item.image
    raise NotFound()


def _state(
    assignment: Assignment, progress: Progress, balance: StepBalance, now: datetime, event: str | None,
    *, camp: int | None = None,
) -> dict[str, Any]:
    maze = assignment.maze
    cell = _cell(maze, progress)
    decision = active_loot(progress.student_id, now).first()
    ended = progress.finished_at is not None or (assignment.won_at is not None and assignment.won_at < midnight(now))
    paused = ended or decision is not None or camp is not None or progress.respawn_pending
    enemy = None if progress.respawn_pending else cell.enemy
    if enemy and enemy.kind == MonsterKind.MIMIC and cell.home in assignment.looted_mimics:
        # Здесь только локальное представление встречи. Шаблон общий для всех игроков.
        enemy.drop_item = None
    shop = merchant(progress, now) if not paused and cell.kind == ObjectType.MERCHANT else None
    player = hero(progress.student_id, progress)
    player["loot"] = loot_offer(decision) if decision and decision.progress_id == progress.pk else None
    mask = 0 if cell.enemy or paused or balance.movement_locked_until else exit_mask(maze, progress.position)
    return {
        **_summary(assignment, progress, now),
        "steps": balance.steps,
        "movement_locked_until": balance.movement_locked_until,
        "revision": progress.revision,
        "position": progress.position,
        "facing": progress.facing,
        "checkpoint": progress.checkpoint,
        "camping": progress.tent_day is not None,
        "rest_at": midnight(now, 1) if progress.tent_day == midnight(now).date() else None,
        "camp_pending": camp == assignment.pk,
        "respawn_pending": progress.respawn_pending,
        "directions": [name for name, flag in DIRECTIONS.items() if mask & flag],
        "cell": cell.kind,
        "visited": progress.visited,
        "visited_exits": [exit_mask(maze, index) for index in progress.visited],
        "encounter": enemy,
        "can_open": cell.can_open and not paused,
        "battle": battle_state(enemy, progress, player) if enemy else None,
        "hero": player,
        "shop": shop,
        "event": event,
        "log": progress.log,
        "rolls": progress.turn_rolls,
    }


def _retreat(maze: Maze, progress: Progress) -> None:
    # visited содержит только первые посещения. Обратный проход задаёт последний шаг.
    back = {"UP": "DOWN", "DOWN": "UP", "LEFT": "RIGHT", "RIGHT": "LEFT"}[progress.facing]
    previous = destination(maze, progress.position, back)
    if previous is not None and previous in progress.visited and not is_busy(progress, previous):
        progress.position = previous
        # На освободившуюся клетку за этот шаг мог перейти другой патруль.
        if not _cell(maze, progress, entering=True).enemy:
            progress.facing = back
            progress.log.append("Ты сбежал на предыдущую клетку.")
            return
    if progress.checkpoint is not None:
        progress.position = progress.checkpoint
        progress.log.append("Ты сбежал к сохранённому костру.")
    else:
        progress.position = next(obj["index"] for obj in maze.placements if obj["type"] == ObjectType.START)
        progress.log.append("Ты сбежал на старт.")
    progress.facing = "UP"


def _act(
    maze: Maze, progress: Progress, action: str, item_id: int | None, hand_id: int | None, now: datetime,
    offer_index: int | None, metrics: PilotCounters,
) -> str:
    cell = _cell(maze, progress, lock=True, opening=action == "OPEN")
    if action == "CAST" or not cell.enemy or progress.battle.get("remaining") != 1:
        progress.log = []
    if action == "OPEN":
        if cell.kind != ObjectType.CHEST or not cell.enemy or cell.home is None or progress.battle:
            raise StateConflict("Здесь нет закрытого сундука.")
        # Два ученика могут стоять у одного ещё не открытого сундука.
        warn_if_busy(progress, progress.position)
        engage(progress, cell.enemy, cell.home)
        progress.log.append("В сундуке спрятался мимик!")
        return action
    if action in ("ATTACK", "CAST", "USE", "SWAP", "GUARD", "DODGE", "FLEE", "END_TURN"):
        if cell.enemy and progress.battle and cell.home is not None:
            progress.battle["home"] = cell.home
        event = fight(progress, cell.enemy, action, item_id, hand_id, metrics=metrics)
        if cell.enemy and event == "DEATH":
            metrics.result("DEATH", cell.enemy.pk)
        if cell.enemy and action == "FLEE":
            escaped = event == "FLEE" and not progress.battle
            metrics.result("ESCAPE" if escaped else "FAILED_ESCAPE", cell.enemy.pk)
        if event == "VICTORY":
            mark_victory(progress.assignment, cell.home, now)
        if event == "FLEE" and not progress.battle:
            _retreat(maze, progress)
        return event
    if item_id is None:
        raise StateConflict("Выбери предмет для действия.")
    if cell.enemy:
        raise StateConflict("Сначала заверши бой.")
    if action == "PITCH":
        if progress.tent_day or progress.battle or not progress.pk:
            raise StateConflict("Сейчас нельзя поставить палатку.")
        _, items = get_inventory(progress.student_id)
        tent = next((entry for entry in items if entry.pk == item_id and entry.slot in BAG
                     and entry.snapshot["category"] == "TENT"), None)
        if not tent:
            raise StateConflict("В рюкзаке нет такой палатки.")
        metrics.item("PITCH", tent.snapshot)
        tent.delete()
        progress.tent_day = midnight(now).date()
        progress.log.append("Палатка установлена.")
        return action
    if cell.kind != ObjectType.MERCHANT:
        raise StateConflict("На этой клетке нет торговца.")
    progress.log.append(trade(progress, action, item_id, now, offer_index=offer_index))
    return action


def _save_turn(progress: Progress, balance: StepBalance, now: datetime, event: str, *, moved: bool) -> None:
    # И засада при переходе, и удар в бою могут убить героя. Срок один на все
    # карты и отсчитывается от поражения, даже если игрок закрыл вкладку.
    fields = []
    if moved:
        balance.steps -= 1
        fields.append("steps")
    if event == "DEATH":
        balance.movement_locked_until = midnight(now, 1)
        fields.append("movement_locked_until")
    if fields:
        balance.save(update_fields=fields)
    progress.save()


@transaction.atomic
def play(
    student: User, assignment_id: int, *, direction: str | None = None, revision: int | None = None,
    action: str | None = None, item_id: int | None = None, hand_id: int | None = None,
    confirmed: bool = False, discard_ids: list[int] | None = None, offer_index: int | None = None,
    entering: bool = False,
) -> dict[str, Any]:
    changing = entering or direction is not None or action is not None
    assignments = _assignments(student.pk)
    if changing:
        # Общая строка назначения защищает патрули, захват монстра и первый финиш. Победителя читаем по FK
        # после блокировки: LEFT JOIN мог видеть старую версию во время ожидания.
        assignments = assignments.select_for_update(of=("self",))
    assignment = assignments.filter(pk=assignment_id).first()
    if assignment is None:
        raise NotFound("Лабиринт недоступен.")
    if changing:
        membership_id = Membership.objects.select_for_update().filter(
            group_id=assignment.group_id, student_id=student.pk
        ).values_list("pk", flat=True).first()
        if membership_id is None:
            raise NotFound("Лабиринт недоступен.")
        if not User.objects.select_for_update().filter(
            pk=student.pk, role_id=student.role_id, is_active=True, session_version=student.session_version
        ).exists():
            raise PermissionDenied("Доступ к игре изменился.")

    balances = StepBalance.objects.filter(student_id=student.pk)
    records = Progress.objects.filter(assignment=assignment, student_id=student.pk)
    if changing:
        balances = balances.select_for_update()
        records = records.select_for_update()
    balance = balances.first() or StepBalance(student=student)
    progress = records.first()
    now = current_time()
    if balance.movement_locked_until and now >= balance.movement_locked_until:
        balance.movement_locked_until = None
    maze = assignment.maze
    prepare_day(assignment, now)
    if progress is None:
        start = next(cell["index"] for cell in maze.placements if cell["type"] == ObjectType.START)
        progress = Progress(assignment=assignment, student=student, position=start, visited=[start])
    else:
        progress.assignment = assignment
    # Кубики показываются только в ответ на новый ход. Журнал доступен и после перезагрузки.
    progress.turn_rolls = []
    progress.apply_rest(now)
    finished = progress.finished_at
    if _locked(assignment, now):
        raise StateConflict("Дождись полуночи после первого финиша на предыдущей карте.")
    if changing and assignment.won_at and assignment.won_at < midnight(now):
        raise StateConflict("Игра завершена.")
    # Вопрос исчезает при снятии назначения или закрытии карты в полночь.
    camp = active_runs(student.pk, now).filter(
        camp_membership_id__isnull=False,
    ).values_list("assignment_id", flat=True).first()
    if entering and progress.pk is None:
        # Даже при нуле ходов прохождение сохраняется на всё время назначения.
        # Выход из группы не удаляет его. Повторный вход только читает состояние.
        if camp is not None or active_loot(student.pk, now).exists():
            raise StateConflict("Сначала заверши выбор на другой карте.")
        balance.steps = credit_steps(student, isqrt(min(maze.width, maze.height)))
        progress.save()
    if not changing or entering:
        return _state(assignment, progress, balance, now, None, camp=camp)

    if revision != progress.revision:
        raise StateConflict("Этот ход уже обработан. Обнови состояние игры.")
    if finished:
        raise StateConflict("Ты уже на финише.")
    if progress.respawn_pending:
        if action != "RESPAWN":
            raise StateConflict("Сначала подтверди возврат после поражения.")
        respawn(progress)
        progress.actions += 1
        progress.save()
        return _state(assignment, progress, balance, now, action)
    if action == "RESPAWN":
        raise StateConflict("Вернуться можно только после поражения.")
    if camp is not None and (camp != assignment.pk or action not in CAMP_ACTIONS):
        raise StateConflict("Сначала реши, сохраниться ли у костра.")
    if action in CAMP_ACTIONS:
        if camp != assignment.pk or progress.camp_membership_id != membership_id:
            raise StateConflict("У костра сейчас нет вопроса.")
        if action == "SAVE_CAMP":
            progress.checkpoint = progress.position
            progress.log = ["Точка возврата сохранена у костра."]
        else:
            progress.log = ["Точка возврата не изменилась."]
        progress.camp_membership_id = None
        progress.actions += 1
        progress.save(update_fields=["camp_membership", "checkpoint", "actions", "log"])
        return _state(assignment, progress, balance, now, action)
    # Под блокировкой пользователя проверяем все группы, чтобы до решения о добыче
    # нельзя было освободить место расходованием вещи в другом бою.
    decision = active_loot(student.pk, now).first()
    if decision and (decision.progress_id != progress.pk or action not in ("TAKE", "LEAVE")):
        raise StateConflict("Сначала забери добычу или оставь её на месте победы.")
    if action in ("TAKE", "LEAVE"):
        if not decision or item_id != decision.pk:
            raise StateConflict("Эта добыча недоступна или решение уже принято.")
        progress.log.append(resolve_loot(student.pk, decision, action, discard_ids or []))
        progress.actions += 1
        progress.save(update_fields=["log", "actions"])
        return _state(assignment, progress, balance, now, action)
    if not progress.battle and in_combat(student.pk, exclude_assignment=assignment.pk):
        raise StateConflict("Сначала заверши бой на другой карте.")
    if action is not None:
        metrics = PilotCounters()
        event = _act(maze, progress, action, item_id, hand_id, now, offer_index, metrics)
        progress.actions += 1
        _save_turn(progress, balance, now, event, moved=False)
        result = _state(assignment, progress, balance, now, event)
        metrics.save(now)
        return result

    if _cell(maze, progress, lock=True).enemy:
        raise StateConflict("Сначала заверши бой.")
    if balance.movement_locked_until:
        raise StateConflict("После поражения можно снова ходить с полуночи.")
    if not balance.steps:
        raise StateConflict("Шагов больше нет.")
    target = destination(maze, progress.position, direction)
    if target is None:
        raise StateConflict("В этом направлении нет прохода.")

    # Старые клиенты могут прислать confirmed, но чужой бой пропускать нельзя.
    warn_if_busy(progress, target)
    progress.log = []
    progress.battle = {}
    progress.tent_day = None
    progress.position = target
    progress.facing = direction
    progress.moves += 1
    if target not in progress.visited:
        progress.visited.append(target)
    # Укрытый ученик не становится целью и не перекрывает путь патрулям.
    others = other_players(progress).filter(tent_day__isnull=True).annotate(
        fighting=~Q(battle={}),
    ).values_list("position", "fighting")
    bystanders, fights = set(), set()
    for position, fighting in others:
        (fights if fighting else bystanders).add(position)
    caught = advance(maze, progress, bystanders=bystanders, fights=fights)
    assignment.save(update_fields=["patrols", "patrol_turn", "slain", "slain_on"])
    event = "MOVE"
    cell = _cell(maze, progress, lock=True, entering=True)
    if cell.enemy and cell.home is not None:
        if engage(progress, cell.enemy, cell.home, monster_first=caught):
            event = "DEATH"
    if cell.kind == ObjectType.CAMP:
        progress.camp_membership_id = membership_id
        progress.wounds = 0
        progress.mana_spent = 0
        progress.log.append("Костёр восстановил всё здоровье.")
        camp = assignment.pk
        event = "CAMP"
    if cell.kind == ObjectType.FINISH:
        progress.finished_at = now
        event = "FINISH"
        if assignment.won_at is None:
            assignment.winner = student
            assignment.won_at = progress.finished_at
            assignment.save(update_fields=["winner", "won_at"])
    _save_turn(progress, balance, now, event, moved=True)
    result = _state(assignment, progress, balance, now, event, camp=camp)
    if event == "DEATH" and cell.enemy:
        metrics = PilotCounters()
        metrics.result("DEATH", cell.enemy.pk)
        metrics.save(now)
    return result
