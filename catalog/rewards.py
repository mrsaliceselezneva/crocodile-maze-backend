from secrets import randbelow
from typing import NamedTuple
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce

from core.management_api import StateConflict

from .models import ItemTemplate, MonsterKind, MonsterReward, MonsterTemplate


@transaction.atomic
def award_victory(
    *, victory_id: UUID, player_id: int, monster_id: int, allow_weapon: bool = True,
    is_private: bool = False,
) -> MonsterReward:
    """Записать победу один раз. Остаток оружия конкретного мимика проверяет игра под блокировкой карты."""
    reward = MonsterReward.objects.filter(pk=victory_id).first()
    if reward is None:
        monster = MonsterTemplate.objects.select_for_update().get(
            pk=monster_id, is_active=True, is_archived=False
        )
        # При одновременных запросах бросок делает только создатель записи.
        reward, created = MonsterReward.objects.get_or_create(
            victory_id=victory_id,
            defaults={
                "player_id": player_id,
                "is_private": is_private,
                "monster_id": monster_id,
                "monster_name": monster.name,
                "coins": monster.coins,
                "points": monster.points,
            },
        )
        if created and (monster.is_boss or (allow_weapon and monster.kind == MonsterKind.MIMIC)):
            # При изменении цены или категории выдаём ровно тот шаблон, по которому
            # бросали. Блокировка сохраняется до конца транзакции победы.
            monster.drop_item = ItemTemplate.objects.select_for_update().get(pk=monster.drop_item_id)
            if monster.is_boss and not monster.drop_item_available:
                # Не фиксируем победу без гарантированного предмета даже при ручной правке БД.
                raise StateConflict("Награда босса недоступна. Обратитесь к администратору.")
            chance = monster.drop_chance
            if monster.is_boss or (chance and randbelow(100) < chance):
                reward.item_id = monster.drop_item_id
                reward.item_name = monster.drop_item.name
                reward.save(update_fields=["item_id", "item_name"])

    if reward.player_id != player_id or reward.monster_id != monster_id:
        raise ValueError("Эта победа уже записана для другого игрока или монстра.")
    return reward


class MonsterLoot(NamedTuple):
    coins: int
    items: dict[int, int]
    points: int = 0


def monster_loot(*, player_id: int) -> MonsterLoot:
    """Всего выиграно монет, баллов развития и экземпляров каждого предмета по ID шаблона."""
    # Один JOIN выбирает либо личную долю отряда (в том числе нулевую),
    # либо всю награду за одиночную победу. Предмет учитываем только у получателя.
    rows = MonsterReward.objects.filter(
        Q(shares__player_id=player_id) | Q(shares__isnull=True, player_id=player_id),
    ).values("item_id").annotate(
        total=Sum(Coalesce("shares__coins", "coins")),
        earned=Sum(Coalesce("shares__points", "points")),
        quantity=Count("pk", filter=Q(player_id=player_id)),
    )
    return MonsterLoot(
        coins=sum(row["total"] for row in rows),
        items={row["item_id"]: row["quantity"] for row in rows if row["item_id"] is not None and row["quantity"]},
        points=sum(row["earned"] for row in rows),
    )
