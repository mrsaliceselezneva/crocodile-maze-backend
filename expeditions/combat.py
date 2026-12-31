"""Общие правила боя и завершение одиночных встреч."""

from random import randrange
from typing import Any
from uuid import uuid4

from catalog.models import ActionType, AttackEffect, ItemCategory, MonsterKind, MonsterReward, MonsterTemplate
from catalog.rewards import award_victory
from catalog.stats import attack_stats
from core.management_api import StateConflict
from inventory.models import ARMOR, HANDS, POCKETS, SPELLBOOK, InventoryItem
from inventory.rules import bag_capacity, is_bag, move_plan, playable_snapshot
from inventory.services import get_items
from inventory.trade import receive_reward, wallet

from . import companion_combat, companions, dice, forge, magic, maneuvers, tactics
from .equipment import DAMAGE_EFFECTS, current_health, current_mana, effect, health_limit, mana_limit
from .grants import record_victory_grants
from .models import MonsterExperience, Progress
from .pilot import PilotCounters
from .stats import credit_points, stats_for

SAFE_ACTIONS = (AttackEffect.HEAL, AttackEffect.DEFENSE)


def equipment(items: list[InventoryItem], progress: Progress) -> dict[str, Any]:
    stats = stats_for(progress.student_id)
    active = progress.battle.get("hero_effects", [])
    stats = {**stats, "dexterity": magic.adjusted("dexterity", stats["dexterity"], active)}
    armor = [entry.snapshot for entry in items if entry.slot in ARMOR]
    maximum = health_limit(stats["max_health"], armor)
    capacity = mana_limit(stats["max_mana"], armor)
    defense = sum((item.get("defense") or 0) + effect(item, "defense") for item in armor)
    bonus = sum(effect(item, *DAMAGE_EFFECTS) for item in armor)
    weapons, shields, potions, spells = [], [], [], []
    for entry in items:
        item = playable_snapshot(entry.snapshot)
        option = {
            "id": entry.pk, "name": item["name"],
            "speed": 1 if item["action_type"] == ActionType.QUICK else 2,
            "description": item["description"],
        }
        if entry.slot in HANDS and item["category"] == ItemCategory.WEAPON:
            damage = (item["damage"] or 0) + bonus + effect(item, *DAMAGE_EFFECTS)
            stat = max(item["allowed_stats"], key=stats.__getitem__)
            weapons.append({**option, **magic.traits(item), "value": max(1, damage), "stat": stat, "bonus": stats[stat]})
        if entry.slot in HANDS and item["category"] == ItemCategory.SHIELD:
            protection = (item["defense"] or 0) + effect(item, "defense")
            shields.append({**option, **magic.traits(item), "value": max(1, protection) + (stats["strength"] - 1) // 2})
        if entry.slot in SPELLBOOK and item["category"] == ItemCategory.SPELL:
            spells.append({
                **option, **magic.traits(item), "slot": entry.slot, "speed": 0, "value": item["damage"],
                "stat": "intellect", "bonus": stats["intellect"],
            })
        if (entry.slot in POCKETS or is_bag(entry.slot)) and item["category"] == ItemCategory.CONSUMABLE:
            resource = "mana" if effect(item, "mana") > 0 else "health"
            amount = effect(item, resource)
            if amount > 0:
                potions.append({
                    **option, "speed": 1, "value": amount + (stats["intellect"] - 1) // 2,
                    "slot": entry.slot, "resource": resource,
                })
    return {
        **stats, "health": current_health(maximum, progress), "max_health": maximum,
        "mana": current_mana(capacity, progress), "max_mana": capacity,
        "defense": magic.defense(max(0, defense), active),
        "weapons": weapons, "shields": shields, "potions": potions, "load": maneuvers.load(items),
        "spells": sorted(spells, key=lambda spell: spell["slot"]),
        "enchanted_armor": [item for item in armor if item.get("magic_effect")],
    }


def _swaps(items: list[InventoryItem], strength: int, *, weapons_only: bool = False):
    bag_slots = bag_capacity(strength)
    held = [item for item in items if item.slot in HANDS]
    for pocket in items:
        if pocket.slot not in POCKETS or pocket.snapshot["category"] not in (
            ItemCategory.WEAPON, ItemCategory.SHIELD,
        ):
            continue
        if weapons_only and pocket.snapshot["category"] != ItemCategory.WEAPON:
            continue
        for hand in held:
            try:
                plan = move_plan(items, pocket, hand.slot, bag_slots)
            except StateConflict:
                continue
            # Не оставляем бойца без оружия, если двуручный лук уйдёт в рюкзак.
            if is_bag(plan[hand]) and pocket.snapshot["category"] != ItemCategory.WEAPON:
                continue
            yield {
                "item_id": pocket.pk, "hand_id": hand.pk, "incoming": pocket.snapshot["name"],
                "outgoing": hand.snapshot["name"], "to_bag": is_bag(plan[hand]),
            }, plan


def hero(student_id: int, progress: Progress) -> dict[str, Any]:
    items = get_items(student_id)
    player = equipment(items, progress)
    player["defense"] += progress.battle.get("guard", 0)
    return {
        **player, **wallet(student_id), "skeleton_turns": 0, "companion": companion_combat.view(progress),
        "forge": forge.options(items) if any(s["magic_effect"] == "FORGED" for s in player["spells"]) else None,
        "tent_id": next((entry.pk for entry in items if is_bag(entry.slot) and entry.snapshot["category"] == "TENT"), None)
        if not progress.battle and not progress.tent_day else None,
        "swaps": [swap for swap, _ in _swaps(items, player["strength"])]
        if progress.battle and not progress.respawn_pending else [],
    }


def _memory(monster: MonsterTemplate, progress: Progress) -> dict[str, float]:
    if not tactics.smart(monster):
        return {}
    previous = MonsterExperience.objects.filter(
        student_id=progress.student_id, monster=monster,
    ).first()
    if previous and previous.attacks == [a.pk for a in monster.attacks.all()]:
        return previous.scores
    return {}


def _remember(monster: MonsterTemplate, progress: Progress, memory: dict) -> None:
    # play() уже заблокировал ученика. Прогресс других учеников независим.
    if memory and tactics.smart(monster):
        MonsterExperience.objects.update_or_create(
            student_id=progress.student_id, monster=monster,
            defaults={"attacks": [a.pk for a in monster.attacks.all()], "scores": memory},
        )


def engage(
    progress: Progress, monster: MonsterTemplate, home: int, *, monster_first: bool = False,
) -> str | None:
    """Начинает тот, кто вошёл в клетку. Засада может закончиться гибелью или побегом."""
    result = begin_battle(progress, monster, home, prepare_fighter(progress), monster_first=monster_first)
    return leave_battle(progress, result) if result else None


def prepare_fighter(progress: Progress) -> dict[str, Any]:
    items = get_items(progress.student_id)
    player = equipment(items, progress)
    if not player["weapons"] and not any(_swaps(items, player["strength"], weapons_only=True)):
        raise StateConflict("Для боя сначала возьми оружие в руку в разделе «Рюкзак».")
    return player


def begin_battle(
    progress: Progress, monster: MonsterTemplate, home: int, player: dict, *, monster_first: bool,
) -> str | None:
    """Разыграть засаду. Состояние врага нужно пережившим её напарникам."""
    memory = _memory(monster, progress)
    chances = tactics.probabilities(monster, memory, player, {"health": monster.health})
    progress.battle = {
        "home": home, "attack_index": tactics.choose(chances), "round": 1, "remaining": 2,
        "attacks": [a.pk for a in monster.attacks.all()], "monster_first": monster_first,
    }
    companion_combat.enter(progress, player, progress.log)
    if not monster_first:
        return None
    progress.battle = _current_battle(monster, progress)
    result = _enemy_turn(progress, monster, player, memory)
    _remember(monster, progress, memory)
    return result


def _current_battle(monster: MonsterTemplate, progress: Progress) -> dict[str, Any]:
    attacks = [a.pk for a in monster.attacks.all()]
    saved = progress.battle
    unchanged = saved.get("attacks", attacks) == attacks
    # Для начатых до обновления боёв сохраняем уже показанное действие.
    index = saved.get("attack_index", 0) % len(attacks) if attacks else -1
    return {
        "home": saved.get("home", progress.position),
        "attack_index": index,
        "round": saved.get("round", 1),
        "monster_first": saved.get("monster_first", False),
        "guard": saved.get("guard", 0),
        "defending": saved.get("defending", False),
        "defense_gain": saved.get("defense_gain", 0),
        "dodging": saved.get("dodging", False),
        "remaining": saved.get("remaining", 2) if "round" in saved else 2,
        "companion_remaining": saved.get("companion_remaining"),
        "attacks": attacks,
        "uses": saved.get("uses", {}) if unchanged else {},
        "health": min(saved.get("health", monster.health), monster.health),
        "defense": saved.get("defense", monster.defense),
        "shield": saved.get("shield") if unchanged else None,
        "hero_effects": saved.get("hero_effects", []),
        "enemy_effects": saved.get("enemy_effects", []),
    }


def battle_state(
    monster: MonsterTemplate, progress: Progress, player: dict[str, Any]
) -> dict[str, Any]:
    state = _current_battle(monster, progress)
    memory = _memory(monster, progress)
    effects = state["enemy_effects"]
    index = state["attack_index"]
    # Скрываем отменённый приём, не перебрасывая намерение при чтении.
    if "THUNDER" in effects or (
        "FEAR" in effects and index >= 0 and list(monster.attacks.all())[index].effect not in SAFE_ACTIONS
    ):
        state["attack_index"] = -1
    return {
        **state, "defense": magic.defense(state["defense"], state["enemy_effects"]),
        **maneuvers.options(player, monster, state),
        "chances": tactics.probabilities(monster, memory, player, state),
        "learned": bool(memory),
    }


def _enchant(progress: Progress, effects: list[str], item: dict) -> None:
    code = item.get("magic_effect", "")
    if code == "THUNDER" and randrange(100) >= 25:
        progress.log.append("Гром не оглушил противника.")
        return
    magic.inflict(progress, effects, code, target="Противник")


def _enemy_turn(
    progress: Progress, monster: MonsterTemplate, player: dict[str, Any], memory: dict, *, squad: bool = False,
) -> str | None:
    """Босс получает четыре единицы действий, остальные две. Убивший удар завершает бой сразу."""
    attacks = list(monster.attacks.all())
    battle = progress.battle
    # Уклонение действует только в этот ход, до первого приёма с уроном.
    dodging = battle.pop("dodging", False)
    # Чары брони от ответного удара действуют в следующем раунде.
    incoming = [c for c in battle["hero_effects"] if c == "ECHO" or c in magic.HERO_LUCK]
    reflected: list[str] = []
    active = battle["enemy_effects"]
    budget = tactics.turn_budget(monster)
    if "THUNDER" in active:
        if "FEAR" in active:
            reflected.append("FEAR")
        budget = 0
        progress.log.append(f"{monster.name} пропускает ход из-за грома.")

    def bonus(code: str) -> int:
        return magic.adjusted(code, getattr(monster, code), active)

    index = battle["attack_index"]
    if budget and "FEAR" in active and index >= 0:
        if attacks[index].effect not in SAFE_ACTIONS:
            chances = tactics.probabilities(monster, memory, player, battle, budget)
            index = tactics.choose([w if a.effect in SAFE_ACTIONS else 0 for w, a in zip(chances, attacks)])
        if index < 0:
            progress.log.append(f"{monster.name} теряет одно действие из-за страха.")
            budget -= 1
            index = tactics.choose(tactics.probabilities(monster, memory, player, battle, budget))
    while budget and index >= 0:
        attack = attacks[index]
        budget -= attack.speed
        if not tactics.smart(monster):
            uses = battle["uses"]
            uses[str(index)] = uses.get(str(index), 0) + 1
        if attack.effect == AttackEffect.HEAL:
            benefit = min(monster.health - battle["health"], attack.value)
            battle["health"] += benefit
            progress.log.append(f"{monster.name} восстанавливает {benefit} ед. здоровья.")
        elif attack.effect == AttackEffect.DEFENSE:
            # Эффективность щита станет известна только при следующем ударе игрока.
            if battle["shield"] is not None:
                tactics.learn(monster, memory, player, battle["shield"], 0)
            battle["shield"] = index
            battle["defense"] = monster.defense + attack.value
            progress.log.append(f"{monster.name} усиливает защиту до {battle['defense']} на один удар.")
        else:
            stat = max(attack_stats(attack), key=bonus)
            roll = magic.strike(active, "MONSTER", stat, bonus(stat), player["defense"], attack.value)
            if dodging and roll["face"] not in (1, 20) and roll["damage"]:
                options = maneuvers.options(player, monster, battle)
                if randrange(100) < options["dodge_chance"]:
                    reduced = min(roll["damage"], options["dodge_reduction"])
                    roll.update(damage=roll["damage"] - reduced, dodged=True, reduced=reduced)
                else:
                    progress.log.append("Не удалось уклониться.")
            if roll["damage"] and "BONE" in battle["hero_effects"]:
                battle["hero_effects"].remove("BONE")
                absorbed = min(roll["damage"], 2)
                roll["absorbed"] = absorbed
                roll["damage"] -= absorbed
                progress.log.append(f"Костяной щит поглощает {absorbed} ед. урона.")
            progress.turn_rolls.append(roll)
            benefit = min(roll["damage"], max(1, player["max_health"] - progress.wounds))
            progress.wounds += benefit
            progress.log.append(
                f"{monster.name} · {attack.get_effect_display()} · {dice.describe(roll)}. Потеряно {benefit} ед. здоровья."
            )
            if benefit:
                if attack.effect == AttackEffect.DRAIN:
                    stolen = min(benefit, monster.health - battle["health"])
                    battle["health"] += stolen
                    if stolen:
                        progress.log.append(f"{monster.name} крадёт {stolen} ед. здоровья.")
                status = magic.MONSTER_EFFECTS.get(attack.effect, "")
                if status == "FIRE" and status not in incoming and status not in battle["hero_effects"]:
                    player["defense"] -= 2
                magic.inflict(progress, incoming, status, target="Герой")
                for armor in player["enchanted_armor"]:
                    if magic.pay(progress, player, armor):
                        _enchant(progress, reflected, armor)
            dodging = False
        if attack.effect != AttackEffect.DEFENSE:
            tactics.learn(monster, memory, player, index, benefit)
        # После снятия брони с бонусом HP интерфейс оставляет герою 1 HP.
        # Старые раны сами по себе не смертельны при промахе, лечении или блоке.
        if attack.effect not in (AttackEffect.HEAL, AttackEffect.DEFENSE) and benefit and progress.wounds >= player["max_health"]:
            # В отряде бой продолжается, но ход противника уже закончился.
            if squad:
                magic.poison(progress)
            battle["enemy_effects"] = reflected + [c for c in active if c in magic.ENEMY_LUCK]
            return "SAVED" if companion_combat.rescue(progress, player["max_health"]) else "DEATH"
        if budget:
            index = tactics.choose(tactics.probabilities(monster, memory, player, battle, budget))

    # Яд срабатывает на границе хода даже при оглушении.
    magic.poison(progress)
    battle["hero_effects"] = incoming
    battle["enemy_effects"] = reflected + [c for c in active if c in magic.ENEMY_LUCK]
    if not battle["monster_first"]:
        battle["round"] += 1
    battle["remaining"] = 2
    companion_combat.next_turn(battle)
    player["defense"] -= battle["guard"]
    battle.update(guard=0, defending=False, defense_gain=0)
    if not squad:
        battle["attack_index"] = tactics.choose(tactics.probabilities(monster, memory, player, battle))
    return None


def round_reply(target: Progress, monster: MonsterTemplate, *, squad: bool = True) -> str | None:
    """Один полный ход врага против выбранной цели с её личной защитой и чарами."""
    target.battle = _current_battle(monster, target)
    player = equipment(get_items(target.student_id), target)
    player["defense"] += target.battle["guard"]
    memory = _memory(monster, target)
    next_round = target.battle["round"] + 1
    outcome = _enemy_turn(target, monster, player, memory, squad=squad)
    # При засаде и смертельном ударе счётчик внутри _enemy_turn не увеличивается.
    target.battle["round"] = next_round
    _remember(monster, target, memory)
    return outcome


def record_victory(progress: Progress, monster: MonsterTemplate) -> MonsterReward:
    # Назначение уже заблокировано в play(). Даже у одинаковых мимиков
    # независимый запас оружия, общий для группы и привязанный к исходной клетке.
    assignment = progress.assignment
    home = progress.battle["home"]
    reward = award_victory(
        victory_id=uuid4(), player_id=progress.student_id, monster_id=monster.pk,
        is_private=assignment.private_owner_id is not None,
        allow_weapon=home not in assignment.looted_mimics,
    )
    if reward.item_id is not None and monster.kind == MonsterKind.MIMIC:
        # Даже если победитель оставит находку, этот мимик уже отдал оружие.
        assignment.looted_mimics.append(home)
        assignment.save(update_fields=["looted_mimics"])
    return reward


def _victory(progress: Progress, monster: MonsterTemplate) -> str:
    reward = record_victory(progress, monster)
    progress.battle = {}
    progress.after_victory = True
    progress.log.append(f"Победа над противником «{monster.name}»!")
    if reward.points:
        credit_points(progress.student_id, reward.points)
    progress.log.append(receive_reward(progress.student_id, reward, progress=progress))
    record_victory_grants(progress, reward, shared=False)
    return "VICTORY"


def leave_battle(progress: Progress, result: str) -> str:
    """После передачи состояния врага отряду оформляем личный исход смертельного удара."""
    if result == "SAVED":
        progress.battle = {}
        return "FLEE"
    # Оставляем прохождение заблокированным до подтверждения, даже при перезагрузке.
    progress.battle = {"defeated": True}
    companions.dismiss(progress)
    progress.trail = []
    progress.log.append("Поражение.")
    return "DEATH"


def respawn(progress: Progress) -> None:
    progress.battle = {}
    progress.wounds = 0
    progress.mana_spent = 0
    # Возврат не является шагом. Не добавляем в новую память клетку гибели
    # и не восстанавливаем старый маршрут при подтверждении давнего поражения.
    progress.position = progress.checkpoint if progress.checkpoint is not None else progress.visited[0]
    progress.trail = []
    progress.facing = "UP"
    place = "к сохранённому костру" if progress.checkpoint is not None else "на старт"
    progress.log = [f"Ты вернулся {place} с полным здоровьем."]


def _hit(
    progress: Progress, monster: MonsterTemplate, player: dict, weapon: dict, memory: dict, charged: bool,
    *, companion: bool = False,
) -> bool:
    """Один d20. Эхо повторяет удар по уже изменённой защите, пока цель жива."""
    battle = progress.battle
    effects = battle["enemy_effects"]
    defense = magic.defense(battle["defense"], effects)
    if companion:
        # Личные чары героя на следующий удар не переходят к спутнику.
        roll = dice.strike("COMPANION", weapon["stat"], weapon["bonus"], defense, weapon["value"])
    else:
        roll = magic.strike(battle["hero_effects"], "HERO", weapon["stat"], weapon["bonus"], defense, weapon["value"])
    progress.turn_rolls.append(roll)
    damage = roll["damage"]
    if battle["shield"] is not None:
        prevented = dice.damage(
            roll["face"], roll["bonus"], magic.defense(monster.defense, effects) + dice.BASE_DEFENSE,
            weapon["value"],
        ) - damage
        tactics.learn(monster, memory, player, battle["shield"], max(0, prevented))
        battle["shield"] = None
    if charged and weapon.get("magic_effect") == "DRAIN":
        # Нельзя получить здоровье за урон сверх оставшихся у противника HP.
        stolen = min(progress.wounds, damage, battle["health"])
        progress.wounds -= stolen
        if stolen:
            progress.log.append(f"Кража жизни · восстановлено {stolen} ед. здоровья.")
    battle["health"] -= damage
    battle["defense"] = monster.defense
    progress.log.append(f"{weapon['name']} · {dice.describe(roll)}. Нанесено {damage} ед. урона.")
    if charged and damage and battle["health"] > 0:
        _enchant(progress, effects, weapon)
    if companion and damage and battle["health"] > 0:
        companion_combat.frighten(progress, monster, player)
    return battle["health"] <= 0


def fight(
    progress: Progress, monster: MonsterTemplate | None, action: str,
    item_id: int | None, hand_id: int | None, *, metrics: PilotCounters | None = None,
) -> str:
    if monster and progress.battle.get("enemy_pending"):
        # Учитель убрал последнего бойца круга. Оставшийся игрок ещё не ходит.
        event = round_reply(progress, monster, squad=False)
        event = event or ("VICTORY" if progress.battle["health"] <= 0 else "END_TURN")
    else:
        event = resolve_action(progress, monster, action, item_id, hand_id, metrics=metrics)
    if event == "VICTORY":
        return _victory(progress, monster)
    if event in ("DEATH", "SAVED"):
        return leave_battle(progress, event)
    return event


def resolve_action(
    progress: Progress, monster: MonsterTemplate | None, action: str,
    item_id: int | None, hand_id: int | None, *, metrics: PilotCounters | None = None, defer_enemy: bool = False,
) -> str:
    """В отряде заканчиваем личный ход. Общий ответ врага разыгрывает squad_fight."""
    if action != "USE" and not monster:
        raise StateConflict("На этой клетке нет противника.")
    if action in ("DODGE", "DEFEND", "FLEE", "CAST", *companion_combat.ACTIONS) and not progress.battle:
        raise StateConflict("Это действие доступно только в бою.")
    items = get_items(progress.student_id)
    player = equipment(items, progress)
    if metrics is not None and action in ("ATTACK", "GUARD", "CAST", "USE"):
        # Снимок уже прочитан, после USE экземпляр будет удалён.
        used = next((entry for entry in items if entry.pk == item_id), None)
        if used:
            metrics.item(action, used.snapshot)
    if monster:
        progress.battle = _current_battle(monster, progress)
        player["defense"] += progress.battle["guard"]
    memory = _memory(monster, progress) if monster else {}

    def spend(cost: int) -> None:
        if monster:
            if cost > progress.battle["remaining"]:
                raise StateConflict("Осталось одно действие. Выбери быстрый приём.")
            progress.battle["remaining"] -= cost

    if action in companion_combat.ACTIONS:
        if item_id is not None or hand_id is not None:
            raise StateConflict("Спутник использует только снаряжение в руках.")
        weapon = companion_combat.act(progress, player, action)
        if weapon and _hit(progress, monster, player, weapon, memory, charged=False, companion=True):
            _remember(monster, progress, memory)
            return "VICTORY"
    elif action in ("ATTACK", "CAST") and monster:
        casting = action == "CAST"
        options = player["spells" if casting else "weapons"]
        weapon = next((w for w in options if w["id"] == item_id), None)
        if not weapon:
            raise StateConflict("Выбери заклинание из книги." if casting else "Возьми это оружие в руку.")
        if casting and weapon["magic_effect"] == "GUIDANCE":
            raise StateConflict("Зажечь звезду можно только вне боя.")
        if casting and weapon["magic_effect"] in magic.SUMMONS:
            raise StateConflict("Спутника можно призвать только вне боя.")
        spend(weapon["speed"])
        battle = progress.battle
        if casting and not weapon["value"]:
            magic.prepare(progress, weapon["magic_effect"])
            magic.pay(progress, player, weapon, required=True)
            return action

        echo = not casting and "ECHO" in battle["hero_effects"]
        if echo:
            battle["hero_effects"].remove("ECHO")
        for hit in range(2 if echo else 1):
            if hit:
                progress.log.append("Эхо повторяет удар.")
            charged = magic.pay(progress, player, weapon, required=casting)
            if _hit(progress, monster, player, weapon, memory, charged):
                _remember(monster, progress, memory)
                return "VICTORY"
    elif action == "DODGE":
        if progress.battle["dodging"]:
            raise StateConflict("В этом раунде ты уже готов уклониться.")
        spend(1)
        progress.battle["dodging"] = True
        progress.log.append("Ты готов уклониться от первого удара противника.")
    elif action == "DEFEND":
        battle = progress.battle
        if battle["defending"]:
            raise StateConflict("В этом раунде ты уже пробовал усилить защиту.")
        spend(1)
        options = maneuvers.options(player, monster, battle)
        gain = options["defense_bonus"] if randrange(100) < options["defend_chance"] else 0
        battle.update(defending=True, defense_gain=gain)
        battle["guard"] += gain
        player["defense"] += gain
        # Результат попытки нужен в ответе и после немедленного хода монстра.
        progress.defense_result = gain
        progress.log.append(f"Защита +{gain} на ход противника." if gain else "Не удалось усилить защиту.")
    elif action == "FLEE":
        spend(2)
        if randrange(100) < maneuvers.options(player, monster, progress.battle)["flee_chance"]:
            progress.battle = {}
            return action
        progress.log.append("Не удалось сбежать." if defer_enemy else "Не удалось сбежать. Противник ходит.")
    elif action == "GUARD":
        shield = next((s for s in player["shields"] if s["id"] == item_id), None)
        if not shield:
            raise StateConflict("Возьми щит в руку.")
        spend(shield["speed"])
        if magic.pay(progress, player, shield):
            _enchant(progress, progress.battle["enemy_effects"], shield)
        progress.battle["guard"] += shield["value"]
        player["defense"] += shield["value"]
        progress.log.append(f"{shield['name']} · защита +{shield['value']} на следующий ход противника.")
    elif action == "SWAP":
        exchange = next((
            (swap, plan) for swap, plan in _swaps(items, player["strength"])
            if swap["item_id"] == item_id and swap["hand_id"] == hand_id
        ), None)
        if not exchange:
            raise StateConflict("Выбери оружие в кармане и предмет в руке. Для лука нужен свободный рюкзак.")
        spend(1)
        swap, plan = exchange
        for entry, destination in plan.items():
            entry.slot = destination
        InventoryItem.objects.bulk_update(list(plan), ["slot"])
        player["load"] = maneuvers.load(items)
        progress.log.append(f"В руке теперь «{swap['incoming']}» вместо «{swap['outgoing']}».")
    elif action == "END_TURN":
        spend(progress.battle["remaining"])
        progress.log.append("Ход завершён.")
    elif action == "USE":
        potion = next((p for p in player["potions"] if p["id"] == item_id), None)
        if not potion:
            raise StateConflict("Выбери зелье из кармана или рюкзака.")
        resource = potion["resource"]
        missing = player["max_" + resource] - player[resource]
        restored = min(missing, potion["value"])
        if not restored:
            raise StateConflict("Запас маны полон." if resource == "mana" else "Здоровье уже полное.")
        spend(1)
        if resource == "mana":
            # Снятые чары брони могут скрывать часть расхода. Зелье гасит
            # только свой объём, надевание брони не должно удваивать его.
            progress.mana_spent -= restored
            player["mana"] = current_mana(player["max_mana"], progress)
        else:
            progress.wounds = missing - restored
        consumed = next(entry for entry in items if entry.pk == item_id)
        player["load"] = maneuvers.load([entry for entry in items if entry is not consumed])
        consumed.delete()
        label = "маны" if resource == "mana" else "здоровья"
        progress.log.append(f"{potion['name']} · восстановлено {restored} ед. {label}.")
    else:
        raise StateConflict("Неизвестное действие.")

    if not monster:
        return action
    result = None
    if progress.battle["remaining"] == 0:
        if progress.battle["monster_first"] and not defer_enemy:
            progress.battle["round"] += 1
        if magic.poison(progress, hero_max=player["max_health"]):
            result = "DEATH"
        elif not defer_enemy:
            result = _enemy_turn(progress, monster, player, memory)
        if not result and progress.battle["health"] <= 0:
            result = "VICTORY"
    _remember(monster, progress, memory)
    return result or action
