"""Личный бой на текущей клетке. Время боя не расходует шаги по карте."""

from typing import Any
from uuid import uuid4

from catalog.models import ActionType, AttackEffect, ItemCategory, MonsterIntelligence, MonsterTemplate
from catalog.rewards import award_victory
from core.management_api import StateConflict
from inventory.models import HANDS, POCKETS, InventoryItem
from inventory.services import get_items
from inventory.trade import receive_reward, wallet

from . import tactics
from .models import Progress

BASE_HEALTH = 10
DAMAGE_EFFECTS = ("attack", "fire", "cold_damage", "poison")


def effect(item: dict[str, Any], *codes: str) -> int:
    # Каталог допускает дробные эффекты. В бою очки целые.
    return sum(
        min(1_000_000, max(-1_000_000, int(row["value"])))
        for row in item["effects"] if row["code"] in codes
    )


def speed(item: dict[str, Any]) -> int:
    return 1 if item["action_type"] == ActionType.QUICK else 2


def equipment(items: list[InventoryItem], wounds: int) -> dict[str, Any]:
    armor = [entry.snapshot for entry in items if entry.slot in ("armor", "accessory")]
    maximum = max(1, BASE_HEALTH + sum(effect(item, "health") for item in armor))
    defense = sum((item.get("defense") or 0) + effect(item, "defense") for item in armor)
    bonus = sum(effect(item, *DAMAGE_EFFECTS) for item in armor)
    weapons, potions = [], []
    for entry in items:
        item = entry.snapshot
        option = {
            "id": entry.pk, "name": item["name"], "speed": speed(item),
            "description": item["description"],
        }
        if entry.slot in HANDS and item["category"] == ItemCategory.WEAPON:
            damage = (item["damage"] or 0) + bonus + effect(item, *DAMAGE_EFFECTS)
            weapons.append({**option, "value": max(1, damage)})
        if entry.slot in POCKETS and item["category"] == ItemCategory.CONSUMABLE:
            healing = effect(item, "health")
            if healing > 0:
                potions.append({**option, "value": healing})
    # Даже после продажи последнего оружия остаётся доступное действие.
    weapons.append({
        "id": 0, "name": "Удар рукой", "description": "Удар без оружия.",
        "value": max(1, 1 + bonus), "speed": 1,
    })
    return {
        "health": max(1, maximum - wounds), "max_health": maximum, "defense": max(0, defense),
        "weapons": weapons, "potions": potions,
    }


def hero(student_id: int, progress: Progress) -> dict[str, Any]:
    return {
        **equipment(get_items(student_id), progress.wounds),
        **wallet(student_id),
    }


def _memory(monster: MonsterTemplate, progress: Progress, home: int) -> dict[str, float]:
    if monster.intelligence != MonsterIntelligence.SMART:
        return {}
    # При замене списка действий старые индексы не должны обучать новые приёмы.
    version = [attack.pk for attack in monster.attacks.all()]
    record = progress.lessons.get(str(home))
    if not record or record["attacks"] != version:
        record = {"attacks": version, "scores": {}}
        progress.lessons[str(home)] = record
    return record["scores"]


def engage(progress: Progress, monster: MonsterTemplate, home: int) -> None:
    """Первое намерение фиксируется вместе с шагом или открытием сундука."""
    memory = _memory(monster, progress, home)
    player = equipment(get_items(progress.student_id), progress.wounds)
    chances = tactics.probabilities(monster, memory, player, {"health": monster.health})
    index = tactics.choose(chances)
    progress.battle = {"home": home, "attack_index": index}


def _current_battle(monster: MonsterTemplate, progress: Progress) -> dict[str, Any]:
    attacks = list(monster.attacks.all())
    saved = progress.battle
    # Для начатых до обновления боёв сохраняем уже показанное действие.
    index = saved.get("attack_index", 0) % len(attacks) if attacks else -1
    duration = attacks[index].speed if attacks else 0
    home = saved.get("home", progress.position)
    return {
        "home": home,
        "attack_index": index,
        "remaining": min(saved.get("remaining", duration), duration) or duration,
        "health": min(saved.get("health", monster.health), monster.health),
        "defense": saved.get("defense", monster.defense),
        "shield": saved.get("shield"),
    }


def battle_state(
    monster: MonsterTemplate, progress: Progress, player: dict[str, Any]
) -> dict[str, Any]:
    state = _current_battle(monster, progress)
    memory = _memory(monster, progress, state["home"])
    return {
        **state,
        "chances": tactics.probabilities(monster, memory, player, state),
        "learned": bool(memory),
    }


def _enemy_turns(
    progress: Progress, monster: MonsterTemplate, player: dict[str, Any], elapsed: int
) -> bool:
    """После каждого ответа выбираем новое действие, включая повторы."""
    attacks = list(monster.attacks.all())
    if not attacks:
        return False
    battle = progress.battle
    memory = _memory(monster, progress, battle["home"])
    battle["remaining"] -= elapsed
    while battle["remaining"] <= 0:
        index = battle["attack_index"]
        attack = attacks[index]
        if attack.effect == AttackEffect.HEAL:
            benefit = min(monster.health - battle["health"], attack.value)
            battle["health"] += benefit
            progress.log.append(f"{monster.name} восстанавливает {benefit} ед. здоровья.")
        elif attack.effect == AttackEffect.DEFENSE:
            # Эффективность щита станет известна только при следующем ударе игрока.
            if battle["shield"] is not None:
                tactics.learn(monster, memory, player, battle, battle["shield"], 0)
            battle["shield"] = index
            battle["defense"] = monster.defense + attack.value
            progress.log.append(f"{monster.name} усиливает защиту до {battle['defense']} на один удар.")
        else:
            armor = 0 if attack.effect == AttackEffect.POISON else player["defense"]
            benefit = min(max(1, attack.value - armor), max(1, player["max_health"] - progress.wounds))
            progress.wounds += benefit
            progress.log.append(f"{monster.name} · {attack.get_effect_display()}. Потеряно {benefit} ед. здоровья.")
        if attack.effect != AttackEffect.DEFENSE:
            tactics.learn(monster, memory, player, battle, index, benefit)
        if progress.wounds >= player["max_health"]:
            return True
        next_index = tactics.choose(tactics.probabilities(monster, memory, player, battle))
        battle["attack_index"] = next_index
        battle["remaining"] += attacks[next_index].speed
    return False


def _victory(progress: Progress, monster: MonsterTemplate) -> str:
    # Доступ сюда возможен только под блокировкой прохождения и один раз на клетку.
    reward = award_victory(
        victory_id=uuid4(), player_id=progress.student_id, monster_id=monster.pk,
    )
    home = progress.battle["home"]
    progress.cleared.append(home)
    progress.patrols.pop(str(home), None)
    progress.lessons.pop(str(home), None)
    progress.battle = {}
    progress.log.append(f"Победа над противником «{monster.name}»!")
    progress.log.append(receive_reward(progress.student_id, reward))
    return "VICTORY"


def fight(
    progress: Progress, monster: MonsterTemplate | None, action: str, item_id: int
) -> str:
    items = get_items(progress.student_id)
    player = equipment(items, progress.wounds)
    if monster:
        progress.battle = _current_battle(monster, progress)
    if action == "ATTACK":
        if not monster:
            raise StateConflict("На этой клетке нет противника.")
        weapon = next((w for w in player["weapons"] if w["id"] == item_id), None)
        if not weapon:
            raise StateConflict("Возьми это оружие в руку.")
        battle = progress.battle
        damage = max(1, weapon["value"] - battle["defense"])
        if battle["shield"] is not None:
            prevented = max(1, weapon["value"] - monster.defense) - damage
            memory = _memory(monster, progress, battle["home"])
            tactics.learn(monster, memory, player, battle, battle["shield"], max(0, prevented))
            battle["shield"] = None
        battle["health"] -= damage
        battle["defense"] = monster.defense
        progress.log.append(f"{weapon['name']} · нанесено {damage} ед. урона.")
        if battle["health"] <= 0:
            return _victory(progress, monster)
        elapsed = weapon["speed"]
    else:
        potion = next((p for p in player["potions"] if p["id"] == item_id), None)
        if not potion:
            raise StateConflict("Положи зелье здоровья в карман.")
        restored = min(player["max_health"] - player["health"], potion["value"])
        if not restored:
            raise StateConflict("Здоровье уже полное.")
        # После снятия вещи с бонусом к здоровью старых ран может быть больше нового максимума.
        progress.wounds = player["max_health"] - player["health"] - restored
        next(entry for entry in items if entry.pk == item_id).delete()
        progress.log.append(f"{potion['name']} · восстановлено {restored} ед. здоровья.")
        elapsed = potion["speed"]

    if monster and _enemy_turns(progress, monster, player, elapsed):
        progress.battle = {}
        progress.wounds = 0
        progress.position = progress.checkpoint if progress.checkpoint is not None else progress.visited[0]
        place = "к последнему костру" if progress.checkpoint is not None else "на старт"
        progress.log.append(f"Поражение. Возвращение {place} с полным здоровьем.")
        return "DEATH"
    return action
