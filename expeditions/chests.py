"""Открытие после согласия отряда, под общей блокировкой назначения в play()."""
from datetime import datetime
from secrets import choice, randbelow

from catalog.models import ItemTemplate, MonsterTemplate
from catalog.pricing import safe_chest_odds
from inventory.services import get_inventory
from inventory.trade import place_loot

from . import combat
from .models import Assignment, Progress
from .patrol import mark_victory
from .squad_combat import start_battle


def _find_weapon(assignment: Assignment, monster: MonsterTemplate, home: int) -> ItemTemplate | None:
    if home in assignment.looted_mimics or home in assignment.revealed_mimics:
        return None
    item = ItemTemplate.objects.select_for_update().filter(pk=monster.drop_item_id).first()
    odds = safe_chest_odds(item)
    if odds and randbelow(10_000) < odds:
        return item
    # До победы это один и тот же мимик, даже если герой сбежал или сменился.
    assignment.revealed_mimics.append(home)
    assignment.save(update_fields=["revealed_mimics"])
    return None


def open_chest(team: list[Progress], monster: MonsterTemplate, home: int, now: datetime) -> None:
    # Не даём перебрасывать исход, открывая сундук без готового к бою оружия.
    players = {member.student_id: combat.prepare_fighter(member) for member in team}
    first = team[0]
    assignment = first.assignment
    weapon = _find_weapon(assignment, monster, home)
    if weapon is None:
        first.log = ["В сундуке спрятался мимик!"]
        if len(team) == 1:
            combat.begin_battle(first, monster, home, players[first.student_id], monster_first=False)
        else:
            start_battle(team, monster, home, now, players=players)
        return

    finder = choice(team) if len(team) > 1 else first
    inventory, items = get_inventory(finder.student_id)
    placed = place_loot(inventory, items, weapon, finder)
    assignment.looted_mimics.append(home)
    assignment.save(update_fields=["looted_mimics"])
    mark_victory(assignment, home, now)
    for member in team:
        member.log = ["Сундук открылся без боя."]
        if member == finder:
            member.log.append(
                f"Получено «{weapon.name}»." if placed else f"Освободи место в рюкзаке, чтобы забрать «{weapon.name}»."
            )
        else:
            member.log.append(f"Находка для @{finder.student.username} — «{weapon.name}».")
