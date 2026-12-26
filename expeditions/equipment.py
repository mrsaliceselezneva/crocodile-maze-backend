"""Одинаковый расчёт здоровья для прохождения и окна развития героя."""

from collections.abc import Iterable
from typing import Any

from .models import Progress

DAMAGE_EFFECTS = ("attack", "fire", "cold_damage", "poison")


def effect(item: dict[str, Any], *codes: str) -> int:
    # Каталог допускает дробные эффекты. В бою очки целые.
    return sum(int(row["value"]) for row in item["effects"] if row["code"] in codes)


def health_limit(base: int, armor: Iterable[dict[str, Any]]) -> int:
    return max(1, base + sum(effect(item, "health") for item in armor))


def mana_limit(base: int, armor: Iterable[dict[str, Any]]) -> int:
    return max(1, base + sum(effect(item, "mana") for item in armor))


def current_mana(limit: int, progress: Progress | None) -> int:
    return max(0, limit - (progress.mana_spent if progress else 0))


def current_health(limit: int, progress: Progress | None) -> int:
    if progress is None:
        return limit
    if progress.respawn_pending:
        return 0
    # Снятие предмета с бонусом к здоровью само по себе не убивает героя.
    return max(1, limit - progress.wounds)
