"""Временные эффекты действуют до конца следующего хода цели.

Списки хранятся в battle, поэтому повторное чтение и переподключение не тратят
ману и не двигают таймеры. Повторный эффект обновляет срок без суммирования.
"""
from typing import Any

from core.management_api import StateConflict

from . import dice
from .models import Progress

MONSTER_EFFECTS = {"FIRE": "FIRE", "COLD_DAMAGE": "COLD", "POISON": "POISON"}
NECROMANCY = {"DRAIN", "BONE", "RAISE"}
SKELETON_TURNS = 3
MESSAGES = {
    "COLD": "Холод · ловкость −2",
    "FIRE": "Огонь · защита −2",
    "POISON": "Яд · ещё 1 урон в конце хода",
    "THUNDER": "Гром · пропуск хода",
    "WEAKNESS": "Слабость · сила −2",
    "SILENCE": "Туман разума · интеллект −3",
    "CURSE": "Проклятие · все три характеристики −3",
    "ECHO": "Эхо · следующий удар оружием повторится",
    "FEAR": "Страх · следующее действие без атаки",
    "LUCK": "Удача · следующий бросок +4",
    "CRIT": "Критическая удача · следующая грань 20",
    "JINX": "Неудача · следующий бросок −4",
    "FUMBLE": "Критическая неудача · следующая грань 1",
    "BONE": "Костяной щит · поглотит до 2 ед. урона от первого попадания",
}


HERO_LUCK = ("LUCK", "CRIT")
ENEMY_LUCK = ("JINX", "FUMBLE")


def prepare(progress: Progress, code: str) -> None:
    if code == "RAISE":
        raise StateConflict("Скелета можно поднять только у останков вне боя.")
    hero = code in (*HERO_LUCK, "ECHO", "BONE")
    effects = progress.battle["hero_effects" if hero else "enemy_effects"]
    if code in effects:
        raise StateConflict("Это заклинание уже действует.")
    luck = HERO_LUCK if hero else ENEMY_LUCK
    if code in luck and any(status in effects for status in luck):
        raise StateConflict("На следующий бросок уже наложены чары.")
    inflict(progress, effects, code, target="Герой" if hero else "Противник")


def strike(effects: list[str], side: str, stat: str, bonus: int, defense: int, value: int) -> dict:
    # Модификатор влияет на сравнение с защитой, а критические чары задают именно грань.
    for code, shift, face in (("CRIT", 0, 20), ("FUMBLE", 0, 1), ("LUCK", 4, None), ("JINX", -4, None)):
        if code in effects:
            effects.remove(code)
            return dice.strike(side, stat, bonus + shift, defense, value, face=face)
    return dice.strike(side, stat, bonus, defense, value)


def traits(item: dict[str, Any]) -> dict[str, Any]:
    return {"mana_cost": item.get("mana_cost", 0), "magic_effect": item.get("magic_effect", "")}


def pay(progress: Progress, player: dict, item: dict, *, required: bool = False) -> bool:
    cost = item.get("mana_cost", 0)
    if cost <= 0 or cost > player["mana"]:
        if required:
            raise StateConflict("Недостаточно маны для заклинания.")
        if cost:
            progress.log.append(f"{item['name']} · не хватило маны для чар.")
        return False
    if required and item["magic_effect"] in NECROMANCY:
        if player["health"] <= 1:
            raise StateConflict("Для некромантии нужно хотя бы 2 ед. здоровья.")
        progress.wounds += 1
        player["health"] -= 1
        progress.log.append("Некромантия · здоровье −1.")
    progress.mana_spent += cost
    player["mana"] -= cost
    progress.log.append(f"{item['name']} · мана −{cost}.")
    return True


def raise_skeleton(progress: Progress, player: dict, item_id: int) -> None:
    if progress.battle or progress.position not in progress.assignment.fallen_cells:
        raise StateConflict("Скелета можно поднять только у останков вне боя.")
    if progress.skeleton_turns:
        raise StateConflict("У тебя уже есть скелет.")
    spell = next((s for s in player["spells"] if s["id"] == item_id and s["magic_effect"] == "RAISE"), None)
    if not spell:
        raise StateConflict("Выбери свиток призыва из книги.")
    pay(progress, player, spell, required=True)
    progress.skeleton_turns = SKELETON_TURNS
    progress.log.append("Скелет встал на твою сторону.")


def skeleton_strike(progress: Progress, maximum: int) -> None:
    """Личный союзник действует только в конце собственного хода, до ответа врага."""
    if not progress.skeleton_turns:
        return
    if progress.wounds >= maximum - 1:
        progress.skeleton_turns = 0
        progress.log.append("Осталась последняя единица здоровья. Скелет рассыпался.")
        return
    progress.wounds += 1
    progress.skeleton_turns -= 1
    damage = min(2, progress.battle["health"])
    progress.battle["health"] -= damage
    progress.log.append(f"Скелет наносит {damage} ед. урона за 1 ед. твоего здоровья.")
    if not progress.skeleton_turns:
        progress.log.append("Скелет рассыпался после последнего удара.")


def inflict(progress: Progress, effects: list[str], code: str, *, target: str) -> None:
    if code not in MESSAGES or code in effects:
        return
    effects.append(code)
    progress.log.append(f"{target} · {MESSAGES[code]}.")


PENALTIES = {"strength": ("WEAKNESS", 2), "dexterity": ("COLD", 2), "intellect": ("SILENCE", 3)}


def adjusted(stat: str, value: int, effects: list[str]) -> int:
    if "CURSE" in effects:
        return max(0, value - 3)
    code, amount = PENALTIES[stat]
    return max(0, value - amount) if code in effects else value


def defense(value: int, effects: list[str]) -> int:
    # Собственный бонус может стать отрицательным. К нему по-прежнему прибавляется базовая защита 10.
    return value - 2 if "FIRE" in effects else value


def poison(progress: Progress, *, hero_max: int | None = None) -> bool:
    """Возвращает True, когда последняя единица здоровья снята ядом."""
    battle = progress.battle
    if "POISON" not in battle["hero_effects" if hero_max is not None else "enemy_effects"]:
        return False
    if hero_max is not None:
        progress.wounds += 1
        progress.log.append("Яд наносит тебе 1 ед. урона.")
        return progress.wounds >= hero_max
    battle["health"] -= 1
    progress.log.append("Яд наносит противнику 1 ед. урона.")
    return battle["health"] <= 0
