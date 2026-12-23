"""Характеристики для броска оружия и приёмов монстра, включая старые снимки."""

import re
from typing import Any


STAT_CODES = ("strength", "dexterity", "intellect")
ATTACK_DEFAULTS = {
    "DAMAGE": "strength", "POISON": "dexterity", "FIRE": "intellect", "COLD_DAMAGE": "intellect",
    "DRAIN": "intellect",
}
_WEAPONS = {
    "bow": ("dexterity",),
    "dagger": ("strength", "dexterity"),
    "staff": ("intellect",),
}
_NAMES = {"лук": "bow", "кинжал": "dagger", "посох": "staff"}


def _configured(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(code for code in value if code in STAT_CODES))


def weapon_stats(snapshot: dict) -> list[str]:
    if snapshot.get("category") == "SPELL":
        return ["intellect"]
    if snapshot.get("category") != "WEAPON":
        return []
    if selected := _configured(snapshot.get("allowed_stats")):
        return selected
    illustration = str(snapshot.get("illustration") or "").casefold()
    if illustration in _WEAPONS:
        return list(_WEAPONS[illustration])
    for word in re.findall(r"\w+", str(snapshot.get("name") or "").casefold()):
        key = _NAMES.get(word, word)
        if key in _WEAPONS:
            return list(_WEAPONS[key])
    return ["strength"]


def attack_stats(attack: Any) -> list[str]:
    """Принимает строку MonsterAttack или данные приёма до записи в каталог."""
    effect = attack.get("effect") if isinstance(attack, dict) else attack.effect
    default = ATTACK_DEFAULTS.get(effect)
    if not default:
        return []
    allowed = attack.get("allowed_stats") if isinstance(attack, dict) else getattr(attack, "allowed_stats", None)
    return _configured(allowed) or [default]
