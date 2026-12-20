from secrets import randbelow
from typing import NamedTuple
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Sum

from .models import MonsterKind, MonsterReward, MonsterTemplate


@transaction.atomic
def award_victory(*, victory_id: UUID, player_id: int, monster_id: int) -> MonsterReward:
    """Начислить награду за подтверждённую сервером победу ровно один раз."""
    reward = MonsterReward.objects.filter(pk=victory_id).first()
    if reward is None:
        monster = MonsterTemplate.objects.select_related("drop_item").get(
            pk=monster_id, is_active=True, is_archived=False
        )
        # При одновременных запросах бросок делает только создатель записи.
        reward, created = MonsterReward.objects.get_or_create(
            victory_id=victory_id,
            defaults={
                "player_id": player_id,
                "monster_id": monster_id,
                "monster_name": monster.name,
                "coins": monster.coins,
            },
        )
        if (
            created
            and monster.kind == MonsterKind.MIMIC
            and monster.drop_item_available
            and randbelow(100) < monster.drop_chance
        ):
            reward.item_id = monster.drop_item_id
            reward.item_name = monster.drop_item.name
            reward.save(update_fields=["item_id", "item_name"])

    if reward.player_id != player_id or reward.monster_id != monster_id:
        raise ValueError("Эта победа уже записана для другого игрока или монстра.")
    return reward


class MonsterLoot(NamedTuple):
    coins: int
    items: dict[int, int]


def monster_loot(*, player_id: int) -> MonsterLoot:
    """Всего выиграно монет и экземпляров каждого предмета по ID шаблона."""
    rows = MonsterReward.objects.filter(player_id=player_id).values("item_id").annotate(
        total=Sum("coins"), quantity=Count("pk")
    )
    return MonsterLoot(
        coins=sum(row["total"] for row in rows),
        items={row["item_id"]: row["quantity"] for row in rows if row["item_id"] is not None},
    )
