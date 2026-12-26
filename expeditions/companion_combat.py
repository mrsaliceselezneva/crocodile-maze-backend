"""Действия спутника принадлежат его хозяину, даже если враг общий на отряд."""

from dataclasses import dataclass
from random import randrange

from catalog.models import ItemCategory, MonsterTemplate
from catalog.stats import weapon_stats
from core.management_api import StateConflict
from inventory.companions import equipped

from . import magic
from .companions import UPKEEP
from .equipment import effect
from .models import Progress

ACTIONS = ("COMPANION_ATTACK", "COMPANION_GUARD")
PER_TURN = 2


@dataclass(frozen=True)
class Skills:
    name: str
    attack: int
    defense: int
    stat: str
    bonus: int


def _skills(progress: Progress) -> Skills:
    if progress.companion == "ENT":
        return Skills("Энт", 1, 2, "strength", 1)
    if progress.companion == "WOLF":
        return Skills("Волк", 1, 0, "dexterity", 3)
    if progress.companion == "GOLEM":
        return Skills("Каменный голем", 2, 2, "strength", 0)
    if progress.companion == "FORGED":
        return Skills("Кованый", progress.forged_attack, progress.forged_defense, "strength", 1)
    if progress.companion == "BANSHEE":
        return Skills("Баньши", 1, 0, "intellect", 2)
    if progress.companion != "SKELETON":
        raise StateConflict("Неизвестный компаньон.")
    attack, defense, stat = 1, 1, "strength"
    for entry in equipped(progress.student_id):
        item = entry.snapshot
        if item["category"] == ItemCategory.WEAPON:
            attack = max(1, (item["damage"] or 0) + effect(item, "attack"))
            stat = weapon_stats(item)[0]
        elif item["category"] == ItemCategory.SHIELD:
            defense = max(1, (item["defense"] or 0) + effect(item, "defense"))
    return Skills("Скелет", attack, defense, stat, 2)


def view(progress: Progress) -> dict | None:
    if not progress.companion:
        return None
    skills = _skills(progress)
    daily_cost = int(progress.companion in UPKEEP)
    if progress.companion == "BANSHEE":
        daily_cost += progress.banshee_saves
    return {
        "kind": progress.companion, "remaining": progress.battle.get("companion_remaining") or 0,
        "attack": skills.attack, "defense": skills.defense, "daily_cost": daily_cost,
    }


def enter(progress: Progress, player: dict, log: list[str]) -> None:
    if not progress.companion:
        return
    owner = f"{progress.student.username} · " if progress.squad_id else ""
    if progress.companion in ("SKELETON", "BANSHEE"):
        name = "Скелет" if progress.companion == "SKELETON" else "Баньши"
        if player["health"] <= 1:
            log.append(f"{owner}Последняя единица здоровья. {name} пропустит этот бой.")
            return
        progress.wounds += 1
        player["health"] -= 1
        log.append(f"{owner}{name} вступает в бой · здоровье −1.")
    if progress.companion == "FORGED":
        if not player["mana"]:
            log.append(f"{owner}Не хватает маны. Кованый пропустит этот бой.")
            return
        progress.mana_spent += 1
        player["mana"] -= 1
        log.append(f"{owner}Кованый вступает в бой · мана −1.")
    progress.battle["companion_remaining"] = PER_TURN


def next_turn(battle: dict) -> None:
    # None у тех, кто не оплатил вступление. Даже лечение не заменяет эту плату.
    if battle.get("companion_remaining") is not None:
        battle["companion_remaining"] = PER_TURN


def act(progress: Progress, player: dict, action: str) -> dict | None:
    """Поставить защиту или вернуть параметры удара для общей проверки d20."""
    battle = progress.battle
    if not progress.companion or battle.get("companion_remaining") is None:
        raise StateConflict("В этом бою нет активного спутника.")
    if not battle["companion_remaining"]:
        raise StateConflict("У спутника закончились действия в этом раунде.")
    skills = _skills(progress)
    if action == "COMPANION_GUARD" and not skills.defense:
        raise StateConflict(f"{skills.name} может только атаковать.")
    if action == "COMPANION_GUARD" and progress.companion == "GOLEM":
        if not player["mana"]:
            raise StateConflict("Для защиты каменного голема нужна 1 ед. маны.")
        progress.mana_spent += 1
        player["mana"] -= 1
        progress.log.append("Каменный голем · мана −1.")
    if progress.companion == "SKELETON":
        if player["health"] <= 1:
            raise StateConflict("Для действия скелета нужно хотя бы 2 ед. здоровья.")
        progress.wounds += 1
        player["health"] -= 1
        progress.log.append("Действие скелета · здоровье −1.")
    battle["companion_remaining"] -= 1
    if action == "COMPANION_GUARD":
        battle["guard"] += skills.defense
        progress.log.append(f"{skills.name} · защита +{skills.defense} на следующий ход противника.")
        return None
    return {
        "name": "Крик баньши" if progress.companion == "BANSHEE" else skills.name,
        "stat": skills.stat, "bonus": skills.bonus, "value": skills.attack,
    }


def frighten(progress: Progress, monster: MonsterTemplate, player: dict) -> None:
    effects = progress.battle["enemy_effects"]
    if monster.is_boss or "FEAR" in effects:
        return
    if progress.companion == "BANSHEE" and randrange(100) < 30:
        magic.inflict(progress, effects, "FEAR", target="Крик баньши")
    elif progress.companion == "WOLF" and monster.health < player["max_health"] and randrange(100) < 25:
        magic.inflict(progress, effects, "FEAR", target="Волк напугал противника")


def rescue(progress: Progress, maximum: int) -> bool:
    """Только смертельное попадание. Урон яда в конце хода сюда не попадает."""
    if (
        progress.companion != "BANSHEE" or progress.battle.get("companion_remaining") is None
        or randrange(100) >= 30
    ):
        return False
    progress.wounds = maximum - 1
    progress.banshee_saves += 1
    progress.log.append(f"Баньши спасла героя с 1 HP. Теперь она забирает {1 + progress.banshee_saves} HP в день.")
    return True
