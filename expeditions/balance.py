"""Офлайн-проверка одиночных боёв для команды check_balance."""

from dataclasses import dataclass
from random import Random
from statistics import median
from unittest.mock import patch

from catalog.models import ItemTemplate, MonsterTemplate
from inventory.models import InventoryItem
from inventory.rules import ARMOR_SLOTS
from inventory.starter import STARTER
from inventory.trade import _snapshot

from . import combat, dice, tactics
from .models import Progress

ROUND_LIMIT = 30


@dataclass(frozen=True)
class Profile:
    key: str
    title: str
    health: int
    strength: int
    dexterity: int
    intellect: int
    gear: tuple[str, ...] = ()
    spell: str = "Падающая звезда"
    mana: int = 5

    def inventory(self, catalog: list[ItemTemplate]) -> list[InventoryItem]:
        slots = dict(STARTER)
        by_name = {item.name: item for item in catalog}
        for name in self.gear:
            item = by_name[name]
            slot = ARMOR_SLOTS[item.armor_part] if item.armor_part else "right_hand"
            slots[slot] = _snapshot(item)
        return [
            InventoryItem(pk=pk, slot=slot, snapshot=snapshot)
            for pk, (slot, snapshot) in enumerate(slots.items(), 1)
        ]


PROFILES = (
    Profile("novice", "Новичок", 5, 1, 1, 1),
    Profile("trained", "Опытный", 7, 3, 2, 1, ("Каменный молот", "Кожаная куртка"), "Эхо удара", 6),
    Profile("veteran", "Ветеран", 9, 2, 5, 3, ("Сабля следопыта", "Медный шлем", "Кираса стража"),
            "Грозовой фронт", 8),
)


@dataclass(frozen=True)
class Result:
    monster: str
    kind: str
    intelligence: str
    hero: str
    initiative: str
    tactic: str
    wins: int
    deaths: int
    timeouts: int
    win_pct: float
    median_rounds: float
    long_pct: float
    median_hp_on_win: float | None
    potions_used: int


def _victory(progress: Progress, monster: MonsterTemplate) -> str:
    # Движок уже определил исход. Монеты, баллы и предметы не выдаём.
    progress.battle = {}
    return "VICTORY"


def _duel(
    progress: Progress, monster: MonsterTemplate, monster_first: bool,
    weapon: dict, potion: dict | None, spell: dict | None, mana: int,
) -> tuple[str, int]:
    if combat.engage(progress, monster, 0, monster_first=monster_first):
        return "DEATH", 1
    while (number := progress.battle["round"]) <= ROUND_LIMIT:
        # Зелье используем, когда весь эффект пойдёт на лечение. Для двуручного
        # оружия после этого не хватит времени на удар, поэтому уклоняемся.
        if (spell and mana - progress.mana_spent >= spell["mana_cost"]
                and spell["magic_effect"] not in progress.battle.get("hero_effects", [])
                and spell["magic_effect"] not in progress.battle.get("enemy_effects", [])):
            action, item_id = "CAST", spell["id"]
        elif potion and progress.wounds >= potion["value"]:
            action, item_id = "USE", potion["id"]
            potion = None
        elif weapon["speed"] <= progress.battle["remaining"]:
            action, item_id = "ATTACK", weapon["id"]
        else:
            action, item_id = "DODGE", None
        outcome = combat.fight(progress, monster, action, item_id, None)
        if outcome == "VICTORY":
            return outcome, number
        if outcome == "DEATH":
            # При засаде очередной удар противника уже открывает следующий раунд.
            number += int(monster_first)
            if number <= ROUND_LIMIT:
                return outcome, number
            break
    return "TIMEOUT", ROUND_LIMIT


def simulate(
    monster: MonsterTemplate, profile: Profile, catalog: list[ItemTemplate], *,
    monster_first: bool, use_potion: bool, runs: int, seed: int, learned_after: int = 0, use_magic: bool = False,
) -> Result:
    """Один сценарий. Только для отдельного процесса команды, без запросов к БД."""
    if runs < 1:
        raise ValueError("Нужен хотя бы один бой.")
    if learned_after < 0:
        raise ValueError("Число тренировочных боёв не может быть отрицательным.")
    rng = Random(seed)
    stats = {
        "max_health": profile.health, "max_mana": profile.mana, "strength": profile.strength,
        "dexterity": profile.dexterity, "intellect": profile.intellect,
    }
    initial = profile.inventory(catalog)
    if use_magic:
        scroll = next(entry for entry in catalog if entry.name == profile.spell)
        initial.append(InventoryItem(pk=len(initial) + 1, slot="spell_1", snapshot=_snapshot(scroll)))
    carried = initial.copy()
    progress = Progress(student_id=1, position=0)
    progress.turn_rolls = []
    memory: dict[str, float] = {}
    durations, health = [], []
    timeouts = potions = 0
    # Подменяем только хранилища и источники случайности на время сценария.
    # Броски, инициатива, расходы действий и обучение остаются в игровом движке.
    with (
        patch.object(combat, "get_items", lambda student_id: carried),
        patch.object(combat, "stats_for", lambda student_id: stats),
        patch.object(combat, "_memory", lambda monster, progress: memory),
        patch.object(combat, "_remember", lambda monster, progress, memory: None),
        patch.object(combat, "_victory", _victory),
        patch.object(dice, "randint", rng.randint),
        patch.object(tactics, "choices", rng.choices),
        patch.object(combat, "randrange", rng.randrange),
    ):
        player = combat.equipment(initial, progress)
        weapon, potion = player["weapons"][0], player["potions"][0]
        spell = player["spells"][0] if use_magic else None
        bottle = next(item for item in initial if item.pk == potion["id"])
        bottle.delete = lambda: carried.remove(bottle)

        def duel(roll_seed: int | str) -> tuple[str, int]:
            rng.seed(roll_seed)
            carried[:] = initial
            progress.wounds = 0
            progress.mana_spent = 0
            progress.battle = {}
            progress.log.clear()
            progress.turn_rolls.clear()
            return _duel(progress, monster, monster_first, weapon, potion if use_potion else None, spell, player["max_mana"])

        # Умный противник запоминает результаты только во время подготовки.
        # В зачётных боях он обучается дальше, каждый раз начиная с одной и той же копии.
        if tactics.smart(monster):
            for trial in range(learned_after):
                duel(f"training/{seed}/{trial}")
        trained = memory
        for trial in range(runs):
            memory = trained.copy()
            event, rounds = duel(seed + trial)
            durations.append(rounds)
            if event == "VICTORY":
                health.append(player["max_health"] - progress.wounds)
            timeouts += event == "TIMEOUT"
            potions += len(carried) < len(initial)
    wins = len(health)
    return Result(
        monster.name, monster.kind, monster.intelligence, profile.key, "monster" if monster_first else "hero",
        "magic" if use_magic else "potion" if use_potion else "attack", wins, runs - wins - timeouts, timeouts,
        round(100 * wins / runs, 2), median(durations),
        round(100 * sum(n > 10 for n in durations) / runs, 2),
        median(health) if health else None, potions,
    )
