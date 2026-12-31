from dataclasses import dataclass
from datetime import datetime
from math import isqrt
from typing import Any

from django.db import transaction
from django.db.models import Q, QuerySet
from django.db.models.fields.files import FieldFile
from django.utils.timezone import now as current_time
from rest_framework.exceptions import NotFound

from catalog.models import MonsterKind, MonsterTemplate
from core.management_api import StateConflict
from inventory.rules import is_bag
from inventory.services import active_runs, get_inventory, in_combat
from inventory.trade import active_loot, loot_offer, merchant, offered_item, resolve_loot, trade
from maze.models import Maze, MazeStatus, ObjectType
from users.models import User

from . import companions, guidance, squads
from .busy import is_busy, other_players, warn_if_busy
from .chests import open_chest
from .combat import battle_state, engage, fight, hero, respawn
from .doors import collect as collect_keys, door_between, require_key, view as door_view
from .game_rules import CAMP_ACTIONS, DIRECTIONS, OPPOSITE, destination, earlier_open, exit_mask, midnight
from .group_services import load_squad_winners
from .models import Assignment, AutomaticGrant, Progress, StepBalance, StepGrant
from .patrol import advance, footprints, mark_victory, object_at_player, prepare_day
from .personal import personal_game, personal_list
from .pilot import PilotCounters
from .players import PRIVATE_ROLES
from .squad_combat import squad_fight, start_battle
from .steps import credit_steps

PENDING_CAMP = Q(camp_membership__isnull=False) | Q(private_camp_pending=True)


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
    if assignment.won_at and not winner and not hasattr(assignment, "winner_names"):
        load_squad_winners([assignment])
    source = assignment.schedule
    closes_at = source.closes_at
    return {
        "id": source.pk,
        "group_id": source.group_id,
        "group_name": source.group.name,
        **({"can_manage": assignment.can_manage} if assignment.private_source_id else {}),
        "code": assignment.maze_code,
        "name": maze.name,
        "width": maze.width,
        "height": maze.height,
        "path_length": maze.path_length,
        "started": progress is not None and progress.pk is not None,
        "moves": progress.moves if progress else 0,
        "finished_at": progress.finished_at if progress else None,
        "winner": winner.username if winner else None,
        "winners": [winner.username] if winner else getattr(assignment, "winner_names", []),
        "won_at": source.won_at,
        "closes_at": closes_at,
        "closed": closes_at is not None and now >= closes_at,
        "locked": locked,
    }


def game_list(user: User) -> dict[str, Any]:
    student_id = user.pk
    private = user.role.code in PRIVATE_ROLES
    # Для списка не загружаем сетки и историю посещённых клеток.
    assignments = personal_list(user) if private else list(
        _assignments(student_id).select_related("winner").defer(
            "maze__walls", "maze__placements", "patrols", "slain", "private_layout"
        ).order_by("group_id", "pk")
    )
    load_squad_winners(assignments)
    progress = {
        row.assignment_id: row for row in Progress.objects.filter(
            assignment_id__in=[a.pk for a in assignments if a.pk], student_id=student_id
        ).only("assignment_id", "moves", "finished_at", "camp_membership_id", "private_camp_pending")
    }
    now = current_time()
    pending: set[int] = set()
    results = []
    camp = None
    for assignment in assignments:
        personal = progress.get(assignment.pk)
        group_id = assignment.schedule.group_id
        summary = _summary(assignment, personal, now, locked=group_id in pending)
        results.append(summary)
        if not summary["closed"]:
            if (personal and not personal.finished_at and not summary["locked"]
                    and (personal.camp_membership_id or personal.private_camp_pending)):
                camp = summary["id"]
            pending.add(group_id)
    steps = StepBalance.objects.filter(student_id=student_id).values_list("steps", flat=True).first()
    listing = {"steps": companions.preview_steps({student_id: steps or 0}, now)[student_id], "results": results}
    if camp is not None:
        listing["camp_assignment_id"] = camp
    decision = active_loot(student_id, now).values_list(
        "progress__assignment__private_source_id" if private else "progress__assignment_id", flat=True,
    ).first()
    if decision is not None:
        listing["loot_assignment_id"] = decision
    return listing


def _locked(assignment: Assignment, now: datetime) -> bool:
    source = assignment.schedule
    return earlier_open(source.group_id, source.pk, now).exists()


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


def visible_image(user: User, assignment_id: int, item_id: int | None) -> FieldFile:
    # Не открываем ученику каталог. Изображения доступны только в текущей встрече.
    student_id = user.pk
    assignment = (personal_game(user, assignment_id) if user.role.code in PRIVATE_ROLES else
                  _assignments(student_id).defer("maze__walls").filter(pk=assignment_id).first())
    now = current_time()
    if not assignment or not assignment.pk or assignment.schedule.is_closed(now) or _locked(assignment, now):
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
        if active_runs(student_id, now).filter(PENDING_CAMP).exists():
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
    ended = progress.finished_at is not None or assignment.schedule.is_closed(now)
    paused = ended or decision is not None or camp is not None or progress.respawn_pending
    enemy = None if progress.respawn_pending else cell.enemy
    if enemy and enemy.kind == MonsterKind.MIMIC and cell.home in assignment.looted_mimics:
        # Здесь только локальное представление встречи. Шаблон общий для всех игроков.
        enemy.drop_item = None
    shop = merchant(progress, now) if not paused and cell.kind == ObjectType.MERCHANT else None
    player = hero(progress.student_id, progress)
    player["loot"] = loot_offer(decision) if decision and decision.progress_id == progress.pk else None
    squad = squads.state(progress, now) if assignment.group_id else None
    stopped = paused or balance.movement_locked_until or (squad and squad["steps"] == 0)
    mask = 0 if cell.enemy or stopped else exit_mask(maze, progress.position)
    locks = door_view(maze, progress) if maze.doors else None
    if locks:
        for door in locks["doors"]:
            if door["locked"]:
                mask &= ~DIRECTIONS[door["direction"]]
    hint = guidance.view(maze, progress, now, mask) if not ended else None
    return {
        **_summary(assignment, progress, now),
        **({"guidance": hint} if hint else {}),
        **({"locks": locks} if locks else {}),
        **({"squad": squad} if squad else {}),
        "steps": balance.steps,
        "movement_locked_until": balance.movement_locked_until,
        "revision": progress.revision,
        "position": progress.position,
        "facing": progress.facing,
        "checkpoint": progress.checkpoint,
        "camping": progress.tent_day is not None,
        "rest_at": midnight(now, 1) if progress.tent_day == midnight(now).date() else None,
        "camp_pending": camp is not None and camp == assignment.pk,
        "respawn_pending": progress.respawn_pending,
        "directions": [name for name, flag in DIRECTIONS.items() if mask & flag],
        "cell": cell.kind,
        "visited": progress.visited,
        "visited_exits": [exit_mask(maze, index) for index in progress.visited],
        "memory": progress.memory(player["intellect"], maze.width),
        "tracks": footprints(assignment, progress.position),
        "fallen": progress.position in assignment.fallen_cells,
        "after_victory": progress.after_victory,
        "encounter": enemy,
        "can_open": cell.can_open and not paused,
        "battle": battle_state(enemy, progress, player) if enemy else None,
        "hero": player,
        "shop": shop,
        "event": event,
        "log": progress.log,
        "rolls": progress.turn_rolls,
        **({"defense_result": progress.defense_result} if hasattr(progress, "defense_result") else {}),
    }


def _retreat(maze: Maze, progress: Progress, now: datetime) -> None:
    # visited содержит только первые посещения. Обратный проход задаёт последний шаг.
    back = OPPOSITE[progress.facing]
    previous = destination(maze, progress.position, back)
    door = door_between(maze, progress.position, previous) if previous is not None else None
    if (previous is not None and previous in progress.visited and (not door or door in progress.door_keys)
            and not is_busy(progress, previous)):
        origin = progress.position
        progress.position = previous
        # На освободившуюся клетку за этот шаг мог перейти другой патруль.
        cell = _cell(maze, progress, entering=True)
        progress.position = origin
        if not cell.enemy:
            progress.arrive(previous, back)
            if cell.kind == ObjectType.CAMP:
                progress.camp_day = midnight(now).date()
            progress.facing = back
            progress.log.append("Ты сбежал на предыдущую клетку.")
            return
    if progress.checkpoint is not None:
        progress.arrive(progress.checkpoint)
        progress.camp_day = midnight(now).date()
        progress.log.append("Ты сбежал к сохранённому костру.")
    else:
        progress.arrive(next(obj["index"] for obj in maze.placements if obj["type"] == ObjectType.START))
        progress.log.append("Ты сбежал на старт.")
    progress.facing = "UP"


def _act(
    maze: Maze, progress: Progress, action: str, item_id: int | None, hand_id: int | None, now: datetime,
    offer_index: int | None, metrics: PilotCounters, sword_id: int | None, shield_id: int | None, confirmed: bool,
) -> str:
    cell = _cell(maze, progress, lock=True, opening=action == "OPEN")
    if action == "CAST" or not cell.enemy or progress.battle.get("remaining") != 1:
        progress.log = []
    if action in ("OPEN", "PITCH"):
        progress.after_victory = False
    if action == "OPEN":
        if cell.kind != ObjectType.CHEST or not cell.enemy or cell.home is None or progress.battle:
            raise StateConflict("Здесь нет закрытого сундука.")
        # Два ученика могут стоять у одного ещё не открытого сундука.
        warn_if_busy(progress, progress.position)
        open_chest([progress], cell.enemy, cell.home, now)
        return action
    if action in (
        "ATTACK", "CAST", "USE", "SWAP", "GUARD", "DODGE", "DEFEND", "FLEE", "END_TURN",
        "COMPANION_ATTACK", "COMPANION_GUARD",
    ):
        if cell.enemy and progress.battle and cell.home is not None:
            progress.battle["home"] = cell.home
        event = fight(progress, cell.enemy, action, item_id, hand_id, metrics=metrics)
        if cell.enemy and event == "DEATH":
            metrics.result("DEATH", cell.enemy.pk)
        if cell.enemy and (action == "FLEE" or event == "FLEE"):
            escaped = event == "FLEE" and not progress.battle
            metrics.result("ESCAPE" if escaped else "FAILED_ESCAPE", cell.enemy.pk)
        if event == "VICTORY":
            mark_victory(progress.assignment, cell.home, now)
        if event == "FLEE" and not progress.battle:
            _retreat(maze, progress, now)
        return event
    if cell.enemy:
        raise StateConflict("Сначала заверши бой.")
    if action in ("RAISE", "SUMMON", "DISMISS", "FORGE"):
        companions.command(
            progress, hero(progress.student_id, progress), action, item_id, now,
            sword_id=sword_id, shield_id=shield_id, confirmed=confirmed,
        )
        return action
    if item_id is None:
        raise StateConflict("Выбери предмет для действия.")
    if action == "GUIDANCE":
        guidance.cast(maze, progress, hero(progress.student_id, progress), item_id, now)
        return action
    if action == "PITCH":
        if progress.tent_day or progress.battle or not progress.pk:
            raise StateConflict("Сейчас нельзя поставить палатку.")
        _, items = get_inventory(progress.student_id)
        tent = next((entry for entry in items if entry.pk == item_id and is_bag(entry.slot)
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
        # Строка назначения уже заблокирована. Остаётся один знак без имени погибшего.
        assignment = progress.assignment
        if progress.position not in assignment.fallen_cells:
            assignment.fallen_cells.append(progress.position)
            assignment.save(update_fields=["fallen_cells"])
        balance.movement_locked_until = midnight(now, 1)
        fields.append("movement_locked_until")
    if fields:
        balance.save(update_fields=fields)
    progress.save()


@transaction.atomic
def play(
    student: User, assignment_id: int, *, direction: str | None = None, revision: int | None = None,
    action: str | None = None, item_id: int | None = None, hand_id: int | None = None,
    sword_id: int | None = None, shield_id: int | None = None,
    confirmed: bool = False, discard_ids: list[int] | None = None, offer_index: int | None = None,
    entering: bool = False, squad_command: str | None = None, target_id: int | None = None,
    note: str | None = None,
) -> dict[str, Any]:
    changing = entering or direction is not None or action is not None or squad_command is not None
    if student.role.code in PRIVATE_ROLES:
        if squad_command:
            raise NotFound("В личной игре нет отрядов.")
        assignment = personal_game(student, assignment_id, changing=changing, entering=entering)
        memberships = {student.pk: None}
    else:
        # Общая строка назначения защищает патрули, захват монстра и первый финиш.
        # Имена победителей читаем после блокировки, когда предыдущий ход уже зафиксирован.
        # Отряды могли отключить, пока ход ждал освобождения назначения.
        assignments = _assignments(student.pk)
        if changing:
            assignments = assignments.defer("group__allow_squads").select_for_update(of=("self",))
        assignment = assignments.filter(pk=assignment_id).first()
        if assignment is None:
            raise NotFound("Лабиринт недоступен.")
        if changing:
            memberships = squads.lock_players(assignment, student, squad_command, target_id)

    now = current_time()
    if changing:
        companions.settle_locked(memberships, now)
    balances = StepBalance.objects.filter(student_id=student.pk)
    records = Progress.objects.filter(assignment_id=assignment.pk, student_id=student.pk)
    if changing:
        balances = balances.select_for_update()
        records = records.select_for_update()
    balance = balances.first() or StepBalance(student=student)
    progress = records.first()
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
    if not progress.finished_at and not assignment.schedule.is_closed(now):
        progress.apply_rest(now)
    if not changing:
        balance.steps = companions.preview_steps({student.pk: balance.steps}, now)[student.pk]
    finished = progress.finished_at
    if _locked(assignment, now):
        raise StateConflict("Дождись закрытия предыдущей карты. После первого финиша есть ещё весь следующий день.")
    if changing and assignment.schedule.is_closed(now):
        raise StateConflict("Игра завершена.")
    # Вопрос исчезает при снятии назначения или закрытии карты в полночь.
    camp = active_runs(student.pk, now).filter(PENDING_CAMP).values_list("assignment_id", flat=True).first()
    if entering and progress.pk is None:
        # Даже при нуле ходов прохождение сохраняется на всё время назначения.
        # Выход из группы не удаляет его. Повторный вход только читает состояние.
        if camp is not None or active_loot(student.pk, now).exists():
            raise StateConflict("Сначала заверши выбор на другой карте.")
        amount = isqrt(min(maze.width, maze.height))
        balance.steps = credit_steps(student, amount)
        progress.save()
        AutomaticGrant.objects.create(
            student=student, group_id=assignment.group_id, source=AutomaticGrant.Source.START,
            resource=StepGrant.Resource.STEPS, amount=amount, detail=f"Лабиринт {assignment.maze_code}",
        )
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
        if progress.checkpoint is not None:
            progress.camp_day = midnight(now).date()
        progress.actions += 1
        progress.save()
        return _state(assignment, progress, balance, now, action)
    if action == "RESPAWN":
        raise StateConflict("Вернуться можно только после поражения.")
    if camp is not None and (camp != assignment.pk or action not in CAMP_ACTIONS):
        raise StateConflict("Сначала реши, сохраниться ли у костра.")
    if action in CAMP_ACTIONS:
        if camp != assignment.pk or progress.camp_membership_id != memberships[student.pk]:
            raise StateConflict("У костра сейчас нет вопроса.")
        if action == "SAVE_CAMP":
            progress.checkpoint = progress.position
            progress.log = ["Точка возврата сохранена у костра."]
        else:
            progress.log = ["Точка возврата не изменилась."]
        progress.camp_membership_id = None
        progress.private_camp_pending = False
        progress.actions += 1
        progress.save(update_fields=[
            "camp_membership", "private_camp_pending", "checkpoint", "actions", "log", "wounds", "camp_day",
        ])
        return _state(assignment, progress, balance, now, action)
    # Под блокировкой пользователя проверяем все группы, чтобы до решения о добыче
    # нельзя было освободить место расходованием вещи в другом бою.
    decision = active_loot(student.pk, now).first()
    if decision and (decision.progress_id != progress.pk or action not in ("TAKE", "LEAVE")):
        raise StateConflict("Сначала забери добычу или оставь её на месте находки.")
    if action in ("TAKE", "LEAVE"):
        if not decision or item_id != decision.pk:
            raise StateConflict("Эта добыча недоступна или решение уже принято.")
        progress.log.append(resolve_loot(student.pk, decision, action, discard_ids or []))
        progress.actions += 1
        progress.save(update_fields=["log", "actions"])
        return _state(assignment, progress, balance, now, action)
    if not progress.battle and in_combat(student.pk, exclude_assignment=assignment.pk):
        raise StateConflict("Сначала заверши бой на другой карте.")
    if squad_command in ("INVITE", "REVOKE", "ACCEPT", "DECLINE", "LEAVE"):
        squads.change_team(progress, squad_command, target_id, memberships, now)
        return _state(assignment, progress, balance, now, None)
    if squad_command and not progress.squad_id:
        raise StateConflict("Ты не в отряде.")
    if progress.squad_id:
        if action == "PITCH":
            raise StateConflict("Перед ночёвкой выйди из отряда.")
        if progress.battle:
            if direction or squad_command not in (None, "SKIP"):
                raise StateConflict("Сначала заверши бой.")
            return _squad_action(progress, balance, memberships, now, squad_command or action, item_id, hand_id)
        if squad_command == "SKIP":
            raise StateConflict("Сейчас нет совместного боя.")
        if squad_command in squads.COOP_COMMANDS:
            squads.coordinate(progress, squad_command, memberships, now, target_id, item_id, note)
            return _state(assignment, progress, balance, now, None)
        if direction or squad_command or action == "OPEN":
            return _joint_move(progress, balance, memberships, now, squad_command, direction or action)
    if action is not None:
        if action == "GUIDANCE" and (balance.movement_locked_until or not balance.steps):
            raise StateConflict("Зажги звезду, когда снова сможешь ходить.")
        if action in ("PITCH", "OPEN") and progress.pk and assignment.group_id and assignment.group.allow_squads:
            squads.clear_invitations([progress])
        metrics = PilotCounters()
        event = _act(maze, progress, action, item_id, hand_id, now, offer_index, metrics, sword_id, shield_id, confirmed)
        progress.actions += 1
        _save_turn(progress, balance, now, event, moved=False)
        result = _state(assignment, progress, balance, now, event)
        if assignment.group_id:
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
    require_key(maze, [progress], target)
    warn_if_busy(progress, target)
    if progress.pk and assignment.group_id and assignment.group.allow_squads:
        squads.clear_invitations([progress])
    return _cross(progress, [progress], {student.pk: balance}, memberships, now, direction, target)


def _cross(actor, team, balances, memberships, now, direction, target):
    """И одиночка, и команда сдвигают патрули ровно один раз."""
    progress = team[0]  # Инициатор перехода может отличаться от подтвердившего его последним.
    assignment = progress.assignment
    maze = assignment.maze
    for member in team:
        # Напарники могли встретить полночь, пока ждали подтверждения шага.
        if member != actor:
            member.apply_rest(now)
        member.log = []
        member.battle = {}
        member.after_victory = False
        member.tent_day = member.tent_rest_day = None
        member.camp_day = None
        collect_keys(maze, member, target)
        member.arrive(target, direction)
        member.facing = direction
        member.moves += 1
    # Укрытый ученик не становится целью и не перекрывает путь патрулям.
    others = other_players(progress).exclude(student_id__in=[p.student_id for p in team]).filter(tent_day__isnull=True).annotate(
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
        outcome = (start_battle(team, cell.enemy, cell.home, now, monster_first=caught) if len(team) > 1
                   else engage(progress, cell.enemy, cell.home, monster_first=caught))
        if outcome:
            event = outcome
            if len(team) > 1:
                squads.separate(team, progress, now)
            if outcome == "FLEE":
                _retreat(maze, progress, now)
    if cell.kind == ObjectType.CAMP:
        for member in team:
            member.camp_membership_id = memberships[member.student_id]
            member.private_camp_pending = assignment.private_owner_id is not None
            member.camp_day = midnight(now).date()
            member.mana_spent = 0
            member.log.append("Костёр восстановил ману.")
        event = "CAMP"
    if cell.kind == ObjectType.FINISH:
        for member in team:
            companions.dismiss(member)
            member.finished_at = now
        if len(team) > 1:
            squads.separate(team, None, now)
        event = "FINISH"
        if assignment.group_id and assignment.won_at is None:
            assignment.winner_id = progress.student_id if len(team) == 1 else None
            assignment.won_at = now
            assignment.save(update_fields=["winner", "won_at"])
            assignment.winners.add(*(member.student_id for member in team))
    for member in team:
        personal = "MOVE" if event in ("DEATH", "FLEE") and member != progress else event
        _save_turn(member, balances[member.student_id], now, personal, moved=True)
    if assignment.group_id and event in ("DEATH", "FLEE") and cell.enemy:
        metrics = PilotCounters()
        metrics.result("DEATH" if event == "DEATH" else "ESCAPE", cell.enemy.pk)
        metrics.save(now)
    return _state(assignment, actor, balances[actor.student_id], now,
                  "MOVE" if event in ("DEATH", "FLEE") and actor != progress else event,
                  camp=assignment.pk if event == "CAMP" else None)


def _joint_move(actor, balance, memberships, now, command, direction):
    assignment = actor.assignment
    maze = assignment.maze
    team = squads.team_for(actor, memberships)
    if command == "CANCEL":
        squads.vote(team, actor, command, None, now)
        return _state(assignment, actor, balance, now, None)
    if not assignment.group.allow_squads or len(team) < 2:
        raise StateConflict("Совместный переход сейчас недоступен.")
    squads.check_ready(team, now)
    balances = {row.student_id: row for row in StepBalance.objects.select_for_update().filter(
        student_id__in=[p.student_id for p in team],
    ).order_by("student_id")}
    balances[actor.student_id] = balance
    if command == "CONFIRM":
        direction = actor.squad.proposal.get("direction")
    if direction == "OPEN":
        target = actor.position
        cell = _cell(maze, actor, lock=True, opening=True)
        if cell.kind != ObjectType.CHEST or not cell.enemy or cell.home is None:
            raise StateConflict("Здесь нет закрытого сундука.")
    else:
        if len(balances) != len(team) or min(b.steps for b in balances.values()) == 0:
            raise StateConflict("У кого-то в отряде закончились шаги. Для перехода каждому нужен хотя бы один шаг.")
        target = destination(maze, actor.position, direction)
        if target is None:
            raise StateConflict("В этом направлении нет прохода.")
        require_key(maze, team, target)
    warn_if_busy(actor, target)
    decision = squads.vote(team, actor, command, direction, now)
    if not decision:
        return _state(assignment, actor, balance, now, None)
    team.sort(key=lambda member: member.student_id != decision["proposer_id"])
    if direction != "OPEN":
        return _cross(actor, team, balances, memberships, now, direction, target)
    for member in team:
        member.apply_rest(now)
        member.after_victory = False
    open_chest(team, cell.enemy, cell.home, now)
    for member in team:
        member.actions += 1
        member.save()
    return _state(assignment, actor, balance, now, "OPEN")


def _squad_action(actor, balance, memberships, now, action, item_id, hand_id):
    assignment = actor.assignment
    team = squads.team_for(actor, memberships)
    cell = _cell(assignment.maze, actor, lock=True)
    if not cell.enemy or cell.home is None or len(team) < 2:
        raise StateConflict("Совместный бой уже завершён.")
    metrics = PilotCounters()
    for member in team:
        member.apply_rest(now)
    result = squad_fight(team, actor, cell.enemy, action, item_id, hand_id, now, metrics)
    if result.victory:
        mark_victory(assignment, cell.home, now)
    # Ответ монстра приходится на конец круга. Его целью может быть не тот,
    # чей запрос завершил раунд. Последний игрок также мог успеть сбежать.
    leaving = [p for p in team if p.student_id in result.departures]
    if len(team) - len(leaving) < 2 or (result.victory and not assignment.group.allow_squads):
        squads.separate(team, None, now)
    elif leaving:
        squads.separate(team, leaving[0], now)
    if action == "FLEE" and result.event == "FLEE" and actor not in leaving:
        metrics.result("FAILED_ESCAPE", cell.enemy.pk)
    for member in team:
        member.actions += 1
        outcome = result.departures.get(member.student_id)
        if outcome == "FLEE":
            metrics.result("ESCAPE", cell.enemy.pk)
            _retreat(assignment.maze, member, now)
        if outcome == "DEATH":
            metrics.result("DEATH", cell.enemy.pk)
            personal = balance if member == actor else StepBalance.objects.select_for_update().get_or_create(
                student_id=member.student_id,
            )[0]
            _save_turn(member, personal, now, outcome, moved=False)
        else:
            member.save()
    metrics.save(now)
    return _state(assignment, actor, balance, now, result.event)
