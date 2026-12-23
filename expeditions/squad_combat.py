"""Бой отряда. Вызывается внутри транзакции хода под блокировками всех участников."""

from copy import deepcopy
from datetime import datetime, timedelta
from random import choice, sample

from catalog.models import MonsterRewardShare, MonsterTemplate
from core.management_api import StateConflict
from inventory.services import get_items
from inventory.trade import receive_reward

from . import combat, dice, tactics
from .grants import record_victory_grants
from .models import Progress
from .pilot import PilotCounters
from .stats import credit_points

TIMEOUT = timedelta(seconds=60)
ENEMY = (
    "home", "attack_index", "attacks", "round", "monster_first", "uses",
    "health", "defense", "shield", "enemy_effects",
)


def _set_turn(team: list[Progress], order: list[int], turn: int, until: str) -> None:
    for member in team:
        if len(team) == 1:
            for key in ("squad_order", "squad_turn", "squad_until"):
                member.battle.pop(key, None)
        else:
            member.battle.update(squad_order=order.copy(), squad_turn=turn, squad_until=until)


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
    if turn not in remaining:
        turn = _next(order, turn, remaining)
        until = (now + TIMEOUT).isoformat()
    _set_turn(team, remaining, turn, until)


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
) -> bool:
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
    dead = combat.begin_battle(target, monster, home, players[target.student_id], monster_first=monster_first)
    state = combat._current_battle(monster, target)
    if dead:
        combat._defeat(target)
        order.remove(target.student_id)
    survivors = [by_id[uid] for uid in order]
    if dead or (monster_first and target is not survivors[0] and tactics.smart(monster)):
        _retarget(monster, state, survivors[0])
    for member in survivors:
        member.battle = state if member is target else {
            "remaining": 2, "guard": 0, "dodging": False, "hero_effects": [],
        }
    _share_enemy(survivors, state)
    _set_turn(survivors, order, order[0], (now + TIMEOUT).isoformat())
    _share_log(team, target)
    return dead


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


def squad_fight(
    team: list[Progress], actor: Progress, monster: MonsterTemplate, action: str,
    item_id: int | None, hand_id: int | None, now: datetime, metrics: PilotCounters,
) -> str:
    by_id = {member.student_id: member for member in team}
    state = actor.battle
    order = state.get("squad_order", [])
    turn = state.get("squad_turn")
    if not monster or actor.student_id not in by_id or turn not in order or set(order) != set(by_id):
        raise StateConflict("Состав боя изменился. Обнови состояние игры.")
    if action == "SKIP":
        if actor.student_id == turn or now < datetime.fromisoformat(state["squad_until"]):
            raise StateConflict("Пока нельзя пропустить ход напарника.")
        skipped = by_id[turn]
        skipped.battle.update(remaining=2, guard=0, dodging=False, defending=False, defense_gain=0)
        actor.log = [f"{skipped.student.username} пропускает ход. Противник не атакует."]
        actor.turn_rolls = []
        event = "SKIP"
    else:
        if actor.student_id != turn:
            raise StateConflict("Сейчас ход другого участника отряда.")
        if action == "CAST" or state["remaining"] != 1:
            actor.log = [f"Ход · {actor.student.username}"]
        actor.turn_rolls = []
        event = combat.resolve_action(actor, monster, action, item_id, hand_id, metrics=metrics)
        if event == "VICTORY":
            _victory(team, actor, monster)
            _share_log(team, actor)
            return event
    # При успешном побеге resolve_action очищает battle. У остальных остаётся
    # противник с прежними ранами и чарами. После гибели сохраняем и последний удар.
    enemy = actor.battle or state
    if event == "DEATH":
        combat._defeat(actor)
    survivors = [member for member in team if member.battle and not member.respawn_pending]
    remaining = [uid for uid in order if by_id[uid] in survivors]
    if event == "SKIP" or turn not in remaining or enemy["round"] != state["round"]:
        turn = _next(order, turn, remaining)
        if event == "DEATH" or tactics.smart(monster):
            _retarget(monster, enemy, by_id[turn])
    _share_enemy(survivors, enemy)
    _set_turn(survivors, remaining, turn, (now + TIMEOUT).isoformat())
    _share_log(team, actor)
    return event
