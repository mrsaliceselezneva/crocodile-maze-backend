"""Бой отряда. Вызывается внутри транзакции хода под блокировками всех участников."""

from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
from random import choice, sample

from catalog.models import MonsterRewardShare, MonsterTemplate
from core.management_api import StateConflict
from inventory.services import get_items
from inventory.trade import receive_reward

from . import combat, companion_combat, dice, magic, tactics
from .grants import record_victory_grants
from .models import Progress
from .pilot import PilotCounters
from .stats import credit_points

TIMEOUT = timedelta(seconds=60)
ENEMY = (
    "home", "attack_index", "attacks", "round", "monster_first", "uses",
    "health", "defense", "shield", "enemy_effects",
)


@dataclass(frozen=True)
class SquadResult:
    event: str
    departures: dict[int, str]
    victory: bool = False


def _set_turn(team: list[Progress], order: list[int], turn: int, until: str, target: int) -> None:
    for member in team:
        if len(team) == 1:
            for key in ("squad_order", "squad_turn", "squad_until", "squad_target"):
                member.battle.pop(key, None)
        else:
            member.battle.update(squad_order=order.copy(), squad_turn=turn, squad_until=until, squad_target=target)


def _next(order: list[int], turn: int, remaining: list[int]) -> int:
    start = order.index(turn) + 1
    return next(uid for uid in order[start:] + order[:start] if uid in remaining)


def trim_order(team: list[Progress], now: datetime) -> None:
    """Учитель исключил ученика. Только уход текущего бойца запускает таймер заново."""
    if not team or not team[0].battle.get("squad_order"):
        return
    battle = team[0].battle
    order, turn, until = battle["squad_order"], battle["squad_turn"], battle["squad_until"]
    alive = {member.student_id for member in team}
    remaining = [uid for uid in order if uid in alive]
    target = battle.get("squad_target", order[0])
    if target not in remaining:
        target = _next(order, target, remaining)
    if turn not in remaining:
        if not alive.intersection(order[order.index(turn) + 1:]):
            # Последнего в круге исключили. Смерть и добычу можно оформить
            # только в транзакции игрового хода с блокировками всех участников.
            for member in team:
                member.battle["enemy_pending"] = True
        turn = _next(order, turn, remaining)
        until = (now + TIMEOUT).isoformat()
    _set_turn(team, remaining, turn, until, target)


def _share_enemy(team: list[Progress], state: dict) -> None:
    # В каждой записи остаётся полноценный одиночный бой на случай выхода напарников.
    # Защита героя, эффекты на нём и оставшиеся действия принадлежат только ему.
    enemy = {key: state[key] for key in ENEMY}
    for member in team:
        member.battle.update(deepcopy(enemy))


def _share_log(team: list[Progress], actor: Progress) -> None:
    for member in team:
        if member is not actor:
            member.log = actor.log.copy()
            member.turn_rolls = actor.turn_rolls.copy()


def _retarget(monster: MonsterTemplate, state: dict, target: Progress) -> None:
    # У умного монстра своя история приёмов против каждого участника.
    player = combat.equipment(get_items(target.student_id), target)
    memory = combat._memory(monster, target)
    state["attack_index"] = tactics.choose(tactics.probabilities(monster, memory, player, state))


def start_battle(
    team: list[Progress], monster: MonsterTemplate, home: int, now: datetime, *, monster_first: bool = False,
    players: dict[int, dict] | None = None,
) -> str | None:
    """При засаде удар получает инициатор перехода, первый ход героев определяет d20."""
    if players is None:
        players = {member.student_id: combat.prepare_fighter(member) for member in team}
    rolls = {uid: dice.randint(1, 20) for uid in players}
    # При равенстве суммы инициатор (первый в team) имеет преимущество.
    order = sorted(players, key=lambda uid: rolls[uid] + players[uid]["dexterity"], reverse=True)
    by_id = {member.student_id: member for member in team}
    target = team[0] if monster_first else by_id[order[0]]
    target.log = team[0].log.copy()
    target.log.append("Инициатива · " + ", ".join(
        f"{by_id[uid].student.username} {rolls[uid]}+{players[uid]['dexterity']}" for uid in order
    ))
    for member in team:
        member.turn_rolls = []
    result = combat.begin_battle(target, monster, home, players[target.student_id], monster_first=monster_first)
    state = combat._current_battle(monster, target)
    if result:
        result = combat.leave_battle(target, result)
        order.remove(target.student_id)
    survivors = [by_id[uid] for uid in order]
    if result or (monster_first and target is not survivors[0] and tactics.smart(monster)):
        _retarget(monster, state, survivors[0])
    for member in survivors:
        member.battle = state if member is target else {
            "remaining": 2, "guard": 0, "dodging": False, "hero_effects": [],
        }
        if member is not target:
            companion_combat.enter(member, players[member.student_id], target.log)
    _share_enemy(survivors, state)
    _set_turn(survivors, order, order[0], (now + TIMEOUT).isoformat(), order[0])
    _share_log(team, target)
    return result


def _split(total: int, team: list[Progress]) -> dict[int, int]:
    amount, remainder = divmod(total, len(team))
    extra = {member.student_id for member in sample(team, remainder)}
    return {member.student_id: amount + (member.student_id in extra) for member in team}


def _victory(team: list[Progress], actor: Progress, monster: MonsterTemplate) -> None:
    # Один бросок на предмет, в том числе у мимика. Суммы в журнале относятся
    # ко всей встрече, а каждый кошелёк пополняется только на личную долю.
    reward = combat.record_victory(choice(team), monster)
    coins, points = _split(reward.coins, team), _split(reward.points, team)
    if reward.item_id:
        # Окно выбора добычи показывает последнюю строку общего журнала.
        team = sorted(team, key=lambda member: member.student_id == reward.player_id)
    shares = MonsterRewardShare.objects.bulk_create([
        MonsterRewardShare(
            reward=reward, player_id=member.student_id,
            coins=coins[member.student_id], points=points[member.student_id],
        )
        for member in team
    ])
    actor.log.append(f"Победа над противником «{monster.name}»!")
    for member, share in zip(team, shares, strict=True):
        uid = member.student_id
        if share.points:
            credit_points(uid, share.points)
        message = receive_reward(uid, share, progress=member)
        record_victory_grants(member, share, shared=True)
        actor.log.append(f"{member.student.username} · {message}")
        member.battle = {}
        member.after_victory = True


def _reply(
    fighters: list[Progress], target: Progress, source: Progress, monster: MonsterTemplate,
    departures: dict[int, str],
) -> None:
    """Раз в конце круга монстр действует против одной цели. Защита остальных тоже истекает."""
    target.log, target.turn_rolls = source.log, source.turn_rolls
    target.log.append(f"Ход противника · цель @{target.student.username}.")
    result = combat.round_reply(target, monster)
    _share_enemy(fighters, target.battle)
    for member in fighters:
        member.battle.pop("enemy_pending", None)
        if member is target:
            continue
        battle = member.battle
        battle.update(remaining=2, guard=0, dodging=False, defending=False, defense_gain=0)
        companion_combat.next_turn(battle)
        # Удача и эхо ждут следующего броска. Щиты и временные состояния
        # длятся до ответа врага независимо от того, в кого он попал.
        battle["hero_effects"] = [c for c in battle["hero_effects"] if c in (*magic.HERO_LUCK, "ECHO")]
    if result:
        departures[target.student_id] = combat.leave_battle(target, result)
        fighters.remove(target)


def squad_fight(
    team: list[Progress], actor: Progress, monster: MonsterTemplate, action: str,
    item_id: int | None, hand_id: int | None, now: datetime, metrics: PilotCounters,
) -> SquadResult:
    by_id = {member.student_id: member for member in team}
    state = actor.battle
    order = state.get("squad_order", [])
    turn = state.get("squad_turn")
    if not monster or actor.student_id not in by_id or turn not in order or set(order) != set(by_id):
        raise StateConflict("Состав боя изменился. Обнови состояние игры.")
    skipping = action == "SKIP"
    if skipping:
        if actor.student_id == turn or now < datetime.fromisoformat(state["squad_until"]):
            raise StateConflict("Пока нельзя пропустить ход напарника.")
    elif actor.student_id != turn:
        raise StateConflict("Сейчас ход другого участника отряда.")

    # Инициатива не меняется в течение боя. Цель ответа идёт своим кругом.
    target = state.get("squad_target", order[0])
    departures: dict[int, str] = {}
    subject = by_id[turn]
    subject.turn_rolls = []
    pending = state.get("enemy_pending", False)
    if pending:
        subject.log = ["Состав отряда изменился. Сначала противник завершает прошлый круг."]
        event = "END_TURN"
        finished = True
    else:
        if skipping:
            subject.log = [f"{subject.student.username} пропускает ход."]
            subject.battle.update(guard=0, dodging=False, defending=False, defense_gain=0)
        elif action == "CAST" or state["remaining"] != 1:
            subject.log = [f"Ход · {subject.student.username}"]
        outcome = combat.resolve_action(
            subject, monster, "END_TURN" if skipping else action, item_id, hand_id,
            metrics=metrics, defer_enemy=True,
        )
        if outcome == "VICTORY":
            _victory(team, subject, monster)
            _share_log(team, subject)
            return SquadResult("VICTORY", departures, True)
        event = action
        enemy = subject.battle or state  # При успешном побеге общее состояние не менялось.
        if outcome == "DEATH":  # Яд в конце личного хода, в том числе пропущенного.
            departures[turn] = combat.leave_battle(subject, outcome)
        elif not subject.battle:
            departures[turn] = "FLEE"
        finished = turn in departures or not subject.battle["remaining"]
        if finished and turn not in departures:
            subject.battle["remaining"] = 2
            companion_combat.next_turn(subject.battle)
        _share_enemy([member for member in team if member.student_id not in departures], enemy)

    remaining = [uid for uid in order if uid not in departures]
    if target not in remaining:
        target = _next(order, target, remaining)
        _retarget(monster, by_id[target].battle, by_id[target])
        _share_enemy([by_id[uid] for uid in remaining], by_id[target].battle)
    next_turn = _next(order, turn, remaining) if finished else turn
    fighters = [by_id[uid] for uid in remaining]
    victory = False
    if pending or (finished and turn == order[-1]):
        _reply(fighters, by_id[target], subject, monster, departures)
        remaining = [member.student_id for member in fighters]
        if remaining:
            next_turn = remaining[0]
            if fighters[0].battle["health"] <= 0:
                _victory(fighters, subject, monster)
                victory = True
                event = "VICTORY"
            else:
                target = _next(order, target, remaining)
                _retarget(monster, by_id[target].battle, by_id[target])
                _share_enemy(fighters, by_id[target].battle)

    if remaining and not victory:
        until = state["squad_until"] if not finished and action in companion_combat.ACTIONS else (now + TIMEOUT).isoformat()
        _set_turn(fighters, remaining, next_turn, until, target)
    _share_log(team, subject)
    return SquadResult(departures.get(actor.student_id, event), departures, victory)
