from typing import Any, NotRequired, TypedDict

from django.core.files.storage import Storage
from django.db import transaction

from .models import ItemEffect, ItemTemplate, MonsterAttack, MonsterTemplate


def can_hold_weapons(*weapons: ItemTemplate) -> bool:
    """Каждый аргумент соответствует одному экземпляру оружия или щита."""
    hands = [weapon.hands_required for weapon in weapons]
    return all(hands) and sum(hands) <= 2


class EffectData(TypedDict):
    code: str
    value: float


@transaction.atomic
def save_item(
    instance: ItemTemplate | None, *, effects: list[EffectData] | None = None, **fields: Any
) -> ItemTemplate:
    """Записывает шаблон и заменяет эффекты только при передаче полного списка."""
    if instance is None:
        instance = ItemTemplate.objects.create(**fields)
    else:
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
    effect: str
    value: int
    speed: int


@transaction.atomic
def save_monster(
    instance: MonsterTemplate | None, *, attacks: list[AttackData] | None = None, **fields: Any
) -> MonsterTemplate:
    """Сохраняем ID действий и боевой опыт, пока список приёмов не менялся."""
    if instance is None:
        instance = MonsterTemplate.objects.create(**fields)
    else:
        for field, value in fields.items():
            setattr(instance, field, value)
        instance.save(update_fields=[*fields, "updated_at"])
        if attacks is not None:
            current = [
                (row.effect, row.description, row.value, row.speed)
                for row in instance.attacks.all()
            ]
            incoming = [
                (row["effect"], row.get("description", ""), row["value"], row["speed"])
                for row in attacks
            ]
            if current == incoming:
                return instance
            instance.attacks.all().delete()
            getattr(instance, "_prefetched_objects_cache", {}).pop("attacks", None)

    if attacks:
        MonsterAttack.objects.bulk_create(
            [MonsterAttack(monster=instance, **attack) for attack in attacks]
        )
    return instance


def set_archive_status(item: ItemTemplate | MonsterTemplate, *, archived: bool) -> None:
    if item.is_archived == archived:
        return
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
