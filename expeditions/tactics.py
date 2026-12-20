"""Выбор действия по весам и личный опыт умного противника."""

from random import choices

from catalog.models import (
    AttackEffect, MonsterAttack, MonsterIntelligence, MonsterKind, MonsterTemplate,
)


def _smart(monster: MonsterTemplate) -> bool:
    return monster.kind != MonsterKind.MIMIC and monster.intelligence == MonsterIntelligence.SMART


def _key(index: int, attack: MonsterAttack, player: dict) -> str:
    # Не смешиваем удары по разной броне. Яд, защита и лечение от неё не зависят.
    if attack.effect in (AttackEffect.POISON, AttackEffect.DEFENSE, AttackEffect.HEAL):
        return str(index)
    return f"{index}:{min(player['defense'], 4)}"


def probabilities(monster: MonsterTemplate, memory: dict, player: dict, battle: dict) -> list[float]:
    weights = []
    for index, attack in enumerate(monster.attacks.all()):
        factor = 1.0
        if _smart(monster):
            key = _key(index, attack, player)
            if key in memory:
                factor = memory[key]
                if attack.effect == AttackEffect.HEAL and battle["health"] >= monster.health:
                    factor = 0.25
        weights.append(attack.weight * factor)
    total = sum(weights)
    return [100 * weight / total for weight in weights]


def choose(chances: list[float]) -> int:
    return choices(range(len(chances)), weights=chances)[0] if chances else -1


def learn(
    monster: MonsterTemplate, memory: dict, player: dict, battle: dict, index: int, benefit: int,
) -> None:
    if not _smart(monster):
        return
    attacks = list(monster.attacks.all())
    if not 0 <= index < len(attacks):
        return
    attack = attacks[index]
    key = _key(index, attack, player)
    # Половина веса у последнего результата. Множитель 0,25…3 сохраняет шанс
    # попробовать другие действия даже после череды побед или промахов.
    rate = benefit / attack.speed
    target = 1 + 2 * rate / (rate + 3) if rate > 0 else 0.25
    memory[key] = (memory.get(key, 1.0) + target) / 2
