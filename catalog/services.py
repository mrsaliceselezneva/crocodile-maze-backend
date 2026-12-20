from typing import Any, TypedDict

from django.db import transaction

from .models import ItemEffect, ItemTemplate


def can_hold_weapons(*weapons: ItemTemplate) -> bool:
    """Каждый аргумент соответствует одному экземпляру оружия."""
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


def set_archive_status(item: ItemTemplate, *, archived: bool) -> None:
    if item.is_archived == archived:
        return
    item.is_archived = archived
    item.is_active = False
    item.save(update_fields=["is_archived", "is_active", "updated_at"])


def delete_item_permanently(item: ItemTemplate) -> None:
    storage = item.image.storage
    name = item.image.name
    database = item._state.db
    item.delete()
    if not name:
        return

    def remove_unused_image() -> None:
        if not ItemTemplate.objects.using(database).filter(image=name).exists():
            storage.delete(name)

    transaction.on_commit(remove_unused_image, using=database, robust=True)
