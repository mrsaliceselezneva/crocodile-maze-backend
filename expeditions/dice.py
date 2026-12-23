"""Проверки попадания общие для оружия ученика и атак монстра."""

from random import randint

BASE_DEFENSE = 10
STAT_NAMES = {"strength": "сила", "dexterity": "ловкость", "intellect": "интеллект"}


def damage(face: int, bonus: int, target: int, value: int) -> int:
    if face == 1:
        return 0
    if face == 20:
        return value * 2
    return value if face + bonus > target else value // 2


def strike(side: str, stat: str, bonus: int, defense: int, value: int, *, face: int | None = None) -> dict:
    if face is None:
        face = randint(1, 20)
    target = BASE_DEFENSE + defense
    return {
        "side": side, "face": face, "stat": stat, "bonus": bonus, "target": target,
        "damage": damage(face, bonus, target, value), "dodged": False,
    }


def describe(roll: dict) -> str:
    face = roll["face"]
    if face == 1:
        return "d20 · 1, промах"
    if face == 20:
        return "d20 · 20, двойной урон"
    stat, bonus, target = STAT_NAMES[roll["stat"]], roll["bonus"], roll["target"]
    result = "полный урон" if face + bonus > target else "половина урона"
    if roll["dodged"]:
        result = f"уклонение, урон снижен на {roll['reduced']}" if roll["damage"] or roll.get("absorbed") else "ты уклонился от удара"
    elif roll.get("absorbed"):
        result = "щит ослабил удар" if roll["damage"] else "щит остановил удар"
    elif not roll["damage"]:
        result = "промах"
    return f"d20 · {face} {bonus:+d} ({stat}) против {target}, {result}"
