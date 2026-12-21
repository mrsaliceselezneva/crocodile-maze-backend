from typing import Any, NotRequired, TypedDict

from django.core.files.storage import Storage
from django.db import transaction

from core.management_api import StateConflict

from .models import ItemEffect, ItemTemplate, MonsterAttack, MonsterIntelligence, MonsterTemplate
from .stats import attack_stats


def can_hold_weapons(*weapons: ItemTemplate) -> bool:
    """Каждый аргумент соответствует одному экземпляру оружия или щита."""
    hands = [weapon.hands_required for weapon in weapons]
    return all(hands) and sum(hands) <= 2


class EffectData(TypedDict):
    code: str
    value: float


def _check_boss_reward(item: ItemTemplate) -> None:
    # Изменения каталога и выбор награды блокируют строку одного и того же предмета.
    if MonsterTemplate.objects.filter(drop_item=item, intelligence=MonsterIntelligence.BOSS).exists():
        raise StateConflict("Этот предмет гарантирован за победу над боссом. Сначала замените его в награде.")


@transaction.atomic
def save_item(
    instance: ItemTemplate | None, *, effects: list[EffectData] | None = None, **fields: Any
) -> ItemTemplate:
    """Записывает шаблон и заменяет эффекты только при передаче полного списка."""
    if instance is None:
        instance = ItemTemplate.objects.create(**fields)
    else:
        if fields.get("is_active") is False or fields.get("category", instance.category) != instance.category:
            _check_boss_reward(instance)
        for field, value in fields.items():
            setattr(instance, field, value)
        instance.save(update_fields=[*fields, "updated_at"])
        if effects is not None:
            instance.effects.all().delete()
            getattr(instance, "_prefetched_objects_cache", {}).pop("effects", None)

    if effects:
        ItemEffect.objects.bulk_create([ItemEffect(item=instance, **effect) for effect in effects])
    return instance


class AttackData(TypedDict):
    description: NotRequired[str]
    allowed_stats: NotRequired[list[str]]
    effect: str
    value: int
    speed: int


@transaction.atomic
def save_monster(
    instance: MonsterTemplate | None, *, attacks: list[AttackData] | None = None, **fields: Any
) -> MonsterTemplate:
    """Сохраняем ID действий и боевой опыт, пока список приёмов не менялся."""
    previous = list(instance.attacks.all()) if instance is not None and attacks is not None else []
    if instance is None:
        instance = MonsterTemplate.objects.create(**fields)
    else:
        for field, value in fields.items():
            setattr(instance, field, value)
        instance.save(update_fields=[*fields, "updated_at"])
    if attacks is None:
        return instance

    incoming = []
    for index, attack in enumerate(attacks):
        row = MonsterAttack(monster=instance, **attack)
        # Старые клиенты не присылают характеристики при повторном сохранении.
        if "allowed_stats" not in attack and index < len(previous) and previous[index].effect == row.effect:
            row.allowed_stats = previous[index].allowed_stats
        row.allowed_stats = attack_stats(row)
        incoming.append(row)

    def values(row: MonsterAttack) -> tuple:
        return row.effect, row.description, row.value, row.speed, row.allowed_stats

    if list(map(values, previous)) != list(map(values, incoming)):
        if previous:
            instance.attacks.all().delete()
            getattr(instance, "_prefetched_objects_cache", {}).pop("attacks", None)
        MonsterAttack.objects.bulk_create(incoming)
    return instance


def set_archive_status(item: ItemTemplate | MonsterTemplate, *, archived: bool) -> None:
    if item.is_archived == archived:
        return
    if archived and isinstance(item, ItemTemplate):
        _check_boss_reward(item)
    item.is_archived = archived
    item.is_active = False
    item.save(update_fields=["is_archived", "is_active", "updated_at"])


def delete_unused_image_on_commit(
    storage: Storage, name: str | None, *, using: str | None
) -> None:
    """Учитываем все ссылки на файл в обоих каталогах, включая архивные шаблоны."""
    if not name:
        return

    def remove_unused_image() -> None:
        for model in (ItemTemplate, MonsterTemplate):
            if model.objects.using(using).filter(image=name).exists():
                return
        storage.delete(name)

    transaction.on_commit(remove_unused_image, using=using, robust=True)


def delete_template_permanently(item: ItemTemplate | MonsterTemplate) -> None:
    storage = item.image.storage
    name = item.image.name
    database = item._state.db
    item.delete()
    delete_unused_image_on_commit(storage, name, using=database)
