"""Личный бой на текущей клетке. Время боя не расходует шаги по карте."""

from typing import Any
from uuid import uuid4

from catalog.models import ActionType, AttackEffect, ItemCategory, MonsterTemplate
from catalog.rewards import award_victory
from core.management_api import StateConflict
from inventory.models import HANDS, POCKETS, InventoryItem
from inventory.services import get_items
from inventory.trade import receive_reward, wallet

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


def battle_state(monster: MonsterTemplate, progress: Progress) -> dict[str, int]:
    attacks = list(monster.attacks.all())
    saved = progress.battle
    # Шаблон мог измениться между ходами. Не обращаемся к удалённой атаке.
    index = saved.get("attack_index", 0) % len(attacks) if attacks else -1
    duration = attacks[index].speed if attacks else 0
    return {
        "attack_index": index,
        "remaining": min(saved.get("remaining", duration), duration) or duration,
        "health": min(saved.get("health", monster.health), monster.health),
        "defense": saved.get("defense", monster.defense),
    }


def _enemy_turns(
    progress: Progress, monster: MonsterTemplate, player: dict[str, Any], elapsed: int
) -> bool:
    """Разыграть все успевшие действия. Убивший удар не даёт противнику ответить."""
    attacks = list(monster.attacks.all())
    if not attacks:
        return False
    battle = progress.battle
    battle["remaining"] -= elapsed
    while battle["remaining"] <= 0:
        attack = attacks[battle["attack_index"]]
        battle["attack_index"] = (battle["attack_index"] + 1) % len(attacks)
        battle["remaining"] += attacks[battle["attack_index"]].speed
        if attack.effect == AttackEffect.HEAL:
            restored = min(monster.health - battle["health"], attack.value)
            battle["health"] += restored
            progress.log.append(f"{monster.name} восстанавливает {restored} ед. здоровья.")
        elif attack.effect == AttackEffect.DEFENSE:
            battle["defense"] = monster.defense + attack.value
            progress.log.append(f"{monster.name} усиливает защиту до {battle['defense']} на один удар.")
        else:
            armor = 0 if attack.effect == AttackEffect.POISON else player["defense"]
            damage = max(1, attack.value - armor)
            progress.wounds += damage
            progress.log.append(f"{monster.name} · {attack.get_effect_display()}. Потеряно {damage} ед. здоровья.")
            if progress.wounds >= player["max_health"]:
                return True
    return False


def _victory(progress: Progress, monster: MonsterTemplate) -> str:
    # Доступ сюда возможен только под блокировкой прохождения и один раз на клетку.
    reward = award_victory(
        victory_id=uuid4(), player_id=progress.student_id, monster_id=monster.pk,
    )
    progress.cleared.append(progress.position)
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
        progress.battle = battle_state(monster, progress)
    if action == "ATTACK":
        if not monster:
            raise StateConflict("На этой клетке нет противника.")
        weapon = next((w for w in player["weapons"] if w["id"] == item_id), None)
        if not weapon:
            raise StateConflict("Возьми это оружие в руку.")
        battle = progress.battle
        damage = max(1, weapon["value"] - battle["defense"])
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
