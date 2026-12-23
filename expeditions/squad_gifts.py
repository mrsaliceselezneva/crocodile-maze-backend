"""Добровольная передача экземпляра вещи между двумя участниками отряда."""
from datetime import datetime, timedelta

from catalog.models import ItemCategory
from core.management_api import StateConflict
from inventory.models import InventoryItem
from inventory.rules import free_slot, playable_snapshot
from inventory.services import ensure_weapon, get_inventory, player_bag_slots

from .game_rules import closed_assignments
from .models import Squad

COMMANDS = {"OFFER", "RECEIVE", "REFUSE", "WITHDRAW"}
LIFETIME = timedelta(minutes=5)


def current(squad: Squad, now: datetime) -> dict | None:
    gift = squad.gift
    if not gift or datetime.fromisoformat(gift["until"]) <= now:
        return None
    # При расходовании, выбрасывании или передаче на другой карте предмет
    # больше не принадлежит отправителю. Старое предложение нельзя принять.
    if InventoryItem.objects.filter(pk=gift["item_id"], inventory_id=gift["sender_id"]).exists():
        return gift
    return None


def _outgoing(student_id, item_id):
    _, items = get_inventory(student_id)
    outgoing = next((entry for entry in items if entry.pk == item_id), None)
    if not outgoing:
        raise StateConflict("У отправителя уже нет этого предмета.")
    if outgoing.snapshot["category"] == ItemCategory.WEAPON:
        ensure_weapon([entry for entry in items if entry != outgoing])
    return outgoing


def respond(squad, team, actor, command, target_id, item_id, now):
    """Вызов внутри транзакции хода, оба пользователя уже заблокированы."""
    gift = current(squad, now)
    if command == "OFFER":
        if gift:
            raise StateConflict("Сначала завершите текущую передачу.")
        if target_id == actor.student_id or target_id not in team:
            raise StateConflict("Предмет можно предложить только напарнику.")
        outgoing = _outgoing(actor.student_id, item_id)
        # На снятой или закрытой карте предложение нельзя ни принять, ни отозвать.
        pending = Squad.objects.filter(
            assignment__ended_at__isnull=True, gift__item_id=item_id, gift__until__gt=now.isoformat(),
        ).exclude(closed_assignments(now, "assignment__"))
        if pending.exclude(pk=squad.pk).exists():
            raise StateConflict("Этот предмет уже предложен на другой карте.")
        squad.gift = {
            "sender_id": actor.student_id, "recipient_id": target_id, "item_id": item_id,
            "name": playable_snapshot(outgoing.snapshot)["name"], "until": (now + LIFETIME).isoformat(),
        }
        return
    if not gift or gift["item_id"] != item_id:
        raise StateConflict("Предложение уже недействительно.")
    expected = gift["sender_id"] if command == "WITHDRAW" else gift["recipient_id"]
    if actor.student_id != expected:
        raise StateConflict("Ты не можешь ответить на это предложение.")
    if command == "RECEIVE":
        sender = team[gift["sender_id"]]
        outgoing = _outgoing(sender.student_id, item_id)
        inventory, items = get_inventory(actor.student_id)
        slot = free_slot(items, outgoing, player_bag_slots(actor.student_id))
        if slot is None:
            raise StateConflict("Нет места для предмета. Освободи подходящие ячейки или откажись от передачи.")
        # Меняем владельца у существующего экземпляра. Снимок и картинка сохраняются.
        outgoing.inventory = inventory
        outgoing.slot = slot
        outgoing.save(update_fields=["inventory", "slot"])
        sender.log = [f"Ты передал предмет «{gift['name']}» игроку @{actor.student.username}."]
        actor.log = [f"Ты получил предмет «{gift['name']}» от @{sender.student.username}."]
    squad.gift = {}
