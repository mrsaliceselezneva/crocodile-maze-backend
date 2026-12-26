"""Призыв и содержание единственного спутника ученика."""
from collections.abc import Iterable
from datetime import datetime

from django.db import transaction
from django.db.models import F
from django.db.models.functions import Greatest

from core.management_api import StateConflict
from inventory.companions import active_companion, has_items
from users.models import User

from . import forge, magic
from .game_rules import midnight
from .models import Progress, StepBalance, StudentStats
from .progress import CompanionKind
from .steps import MAX_STEPS, dexterity_days, settle_dexterity


UPKEEP = (CompanionKind.SKELETON, CompanionKind.ENT, CompanionKind.FORGED, CompanionKind.BANSHEE)


def dismiss(progress: Progress) -> None:
    progress.companion = ""
    progress.companion_day = None
    progress.skeleton_turns = 0
    progress.banshee_saves = 0
    progress.forged_attack = progress.forged_defense = 0


def command(
    progress: Progress, player: dict, action: str, item_id: int | None, now: datetime, *,
    sword_id: int | None, shield_id: int | None, confirmed: bool,
) -> None:
    if not progress.pk or progress.battle:
        raise StateConflict("Управлять компаньоном можно в начатом лабиринте вне боя.")
    if action == "DISMISS":
        if not progress.companion:
            raise StateConflict("В этом лабиринте нет компаньона.")
        dismiss(progress)
        items = " Его вещи можно забрать в рюкзаке." if has_items(progress.student_id) else ""
        progress.log.append("Ты отпустил компаньона." + items)
        return
    if progress.tent_day:
        raise StateConflict("В палатке нельзя призвать компаньона.")
    if progress.companion or active_companion(progress.student_id, now):
        raise StateConflict("Сначала отпусти действующего компаньона в его лабиринте.")
    if has_items(progress.student_id):
        raise StateConflict("Забери вещи прошлого компаньона в рюкзаке.")
    if action == "RAISE" and progress.position not in progress.assignment.fallen_cells:
        raise StateConflict("Скелета можно поднять только у останков вне боя.")
    allowed = {
        "RAISE": ("RAISE",), "FORGE": ("FORGED",), "SUMMON": ("ENT", "WOLF", "GOLEM", "BANSHEE"),
    }[action]
    spell = next((s for s in player["spells"] if s["id"] == item_id and s["magic_effect"] in allowed), None)
    if not spell:
        raise StateConflict("Выбери подходящий свиток призыва из книги.")
    if spell["magic_effect"] == "BANSHEE" and not progress.after_victory:
        raise StateConflict("Баньши можно призвать только на месте победы до следующего шага.")
    if action == "FORGE":
        if confirmed is not True or not sword_id or not shield_id:
            raise StateConflict("Подтверди безвозвратное уничтожение выбранных меча и щита.")
        forge.create(progress, sword_id, shield_id)
    else:
        magic.pay(progress, player, spell, required=True)
    progress.after_victory = False
    # При возврате в бывшую группу прежний компаньон не должен появиться второй раз.
    Progress.objects.filter(student_id=progress.student_id).exclude(companion="").update(
        companion="", companion_day=None, skeleton_turns=0, banshee_saves=0, forged_attack=0, forged_defense=0,
    )
    progress.companion = CompanionKind.SKELETON if action == "RAISE" else spell["magic_effect"]
    progress.companion_day = midnight(now).date() if progress.companion in UPKEEP else None
    progress.log.append(f"{CompanionKind(progress.companion).label} теперь с тобой.")


def preview_steps(steps: dict[int, int], now: datetime) -> dict[int, int]:
    """На всех картах показываем один баланс, даже если ночной расчёт ещё идёт."""
    if not steps:
        return steps
    today = midnight(now).date()
    due = Progress.objects.filter(
        student_id__in=steps, finished_at__isnull=True, companion=CompanionKind.ENT, companion_day__lt=today,
    )
    for pk, last in due.values_list("student_id", "companion_day"):
        if not active_companion(pk, now):
            continue
        stats = StudentStats.objects.filter(student_id=pk, dexterity__gte=10).first()
        if stats:
            bonus = dexterity_days(stats.dexterity_day, today) * (stats.dexterity // 10)
            if steps[pk] + bonus <= MAX_STEPS:
                steps[pk] += bonus
        steps[pk] = max(0, steps[pk] - (today - last).days)
    return steps


def settle_locked(student_ids: Iterable[int], now: datetime) -> None:
    """Под блокировкой аккаунтов. Срабатывает и при первом ходе до ночного задания."""
    today = midnight(now).date()
    due = Progress.objects.filter(
        student_id__in=student_ids, finished_at__isnull=True, companion_day__lt=today,
        companion__in=UPKEEP,
    )
    for pk in due.values_list("student_id", flat=True).order_by("student_id"):
        run = active_companion(pk, now)
        if not run:
            # За дни без доступа не оставляем долг при восстановлении участия.
            due.filter(student_id=pk).update(companion_day=today)
            continue
        if run.companion == CompanionKind.ENT:
            # При первом действии сразу после полуночи ночной бонус за
            # ловкость может ещё не прийти. Порядок начислений должен совпадать.
            stats = StudentStats.objects.filter(student_id=pk, dexterity__gte=10).first()
            if stats and dexterity_days(stats.dexterity_day, today):
                try:
                    settle_dexterity(run.student, stats, today)
                except StateConflict:
                    pass  # Переполненный баланс. Плата энту освободит место.
            days = (today - run.companion_day).days
            StepBalance.objects.filter(student_id=pk).update(steps=Greatest(F("steps") - days, 0))
            run.companion_day = today
            run.save(update_fields=["companion_day"])
        else:
            run.apply_rest(now)
            run.save(update_fields=["companion_day", "camp_day", "tent_rest_day", "wounds", "mana_spent"])


def daily_upkeep(now: datetime) -> None:
    today = midnight(now).date()
    due = Progress.objects.filter(
        finished_at__isnull=True, assignment__ended_at__isnull=True, companion_day__lt=today,
        companion__in=UPKEEP,
    )
    for pk in due.order_by("student_id").values_list("student_id", flat=True).iterator():
        with transaction.atomic():
            if User.objects.select_for_update(no_key=True).filter(pk=pk).exists():
                settle_locked([pk], now)
