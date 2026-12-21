from secrets import randbelow
from typing import NamedTuple
from uuid import UUID

from django.db import transaction
from django.db.models import Count, Sum

from .models import ItemTemplate, MonsterKind, MonsterReward, MonsterTemplate


@transaction.atomic
def award_victory(
    *, victory_id: UUID, player_id: int, monster_id: int, allow_weapon: bool = True,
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
                "monster_id": monster_id,
                "monster_name": monster.name,
                "coins": monster.coins,
            },
        )
        if created and allow_weapon and monster.kind == MonsterKind.MIMIC:
            # При изменении цены или категории выдаём ровно тот шаблон, по которому
            # бросали. Блокировка сохраняется до конца транзакции победы.
            monster.drop_item = ItemTemplate.objects.select_for_update().get(pk=monster.drop_item_id)
            chance = monster.drop_chance
            if chance and randbelow(100) < chance:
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
