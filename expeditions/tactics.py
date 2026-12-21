"""Изначально все приёмы равновероятны. Настроек вероятности в каталоге нет."""

from random import choices

from catalog.models import (
    AttackEffect, MonsterAttack, MonsterIntelligence, MonsterKind, MonsterTemplate,
)


def smart(monster: MonsterTemplate) -> bool:
    return monster.kind != MonsterKind.MIMIC and monster.intelligence in (
        MonsterIntelligence.SMART, MonsterIntelligence.BOSS,
    )


def turn_budget(monster: MonsterTemplate) -> int:
    return 4 if monster.intelligence == MonsterIntelligence.BOSS else 2


def _key(index: int, attack: MonsterAttack, player: dict) -> str:
    # Для всех атак d20 учитывает защиту цели.
    if attack.effect in (AttackEffect.DEFENSE, AttackEffect.HEAL):
        return str(index)
    return f"{index}:{min(player['defense'], 4)}"


def probabilities(
    monster: MonsterTemplate, memory: dict, player: dict, battle: dict, budget: int = 2,
) -> list[float]:
    weights = []
    for index, attack in enumerate(monster.attacks.all()):
        if attack.speed > budget:
            weights.append(0)
            continue
        if smart(monster):
            key = _key(index, attack, player)
            factor = memory.get(key, 1.0)
            if key in memory and attack.effect == AttackEffect.HEAL and battle["health"] >= monster.health:
                factor = 0.25
        else:
            factor = 1 / (1 + battle.get("uses", {}).get(str(index), 0))
        weights.append(factor)
    total = sum(weights)
    return [100 * weight / total for weight in weights] if total else weights


def choose(chances: list[float]) -> int:
    return choices(range(len(chances)), weights=chances)[0] if any(chances) else -1


def learn(monster: MonsterTemplate, memory: dict, player: dict, index: int, benefit: int) -> None:
    if not smart(monster):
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
