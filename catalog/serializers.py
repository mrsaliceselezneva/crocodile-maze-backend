from math import isfinite
from typing import Any

from django.urls import reverse
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from core.management_api import (
    AdminPageSerializer,
    ListQuerySerializer,
    StrictModelSerializer,
    StrictSerializer,
    ordering_field,
)

from .models import ActionType, ItemCategory, ItemSize, ItemTemplate
from .services import EffectData, save_item


def check_json_types(data: object, **types: tuple[type, ...]) -> None:
    # До преобразований DRF различаем JSON-числа, строки и логические значения.
    if isinstance(data, dict):
        errors = {
            key: ["Неверный тип значения."]
            for key, allowed in types.items()
            if key in data and type(data[key]) not in allowed
        }
        if errors:
            raise serializers.ValidationError(errors)


class ItemEffectSerializer(StrictSerializer):
    code = serializers.SlugField(
        max_length=64, help_text="Код эффекта, например poison для отравления или fire для огня."
    )
    value = serializers.FloatField()

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(data, code=(str,), value=(int, float))
        return super().to_internal_value(data)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # partial=True родителя не делает отдельные поля переданного эффекта необязательными.
        missing = {key: ["Обязательное поле."] for key in ("code", "value") if key not in attrs}
        if missing:
            raise serializers.ValidationError(missing)
        if not isfinite(attrs["value"]):
            raise serializers.ValidationError({"value": ["Введите конечное число."]})
        return attrs


ITEM_FIELDS = (
    "name",
    "description",
    "category",
    "rarity",
    "size",
    "action_type",
    "damage",
    "defense",
    "effects",
    "is_active",
)


class ItemSerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()
    hands_required = serializers.IntegerField(
        read_only=True, help_text="Для оружия 1 или 2 руки, для остальных предметов 0."
    )
    fits_in_pocket = serializers.BooleanField(
        read_only=True, help_text="Только маленькие предметы помещаются в карман."
    )
    effects = ItemEffectSerializer(many=True, read_only=True)

    class Meta:
        model = ItemTemplate
        fields = (
            "id", *ITEM_FIELDS, "image", "equipment_slot", "hands_required", "fits_in_pocket",
            "is_usable", "is_equippable", "is_archived",
            "created_at", "updated_at",
        )
        read_only_fields = fields

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_image(self, obj: ItemTemplate) -> str | None:
        if not obj.image:
            return None
        url = reverse("admin-item-image", kwargs={"pk": obj.pk})
        request = self.context.get("request")
        return request.build_absolute_uri(url) if request is not None else url


class ItemWriteSerializer(StrictModelSerializer):
    damage = serializers.IntegerField(
        min_value=1, max_value=2_147_483_647, allow_null=True, required=False,
        help_text="Урон. Обязателен только у оружия.",
    )
    defense = serializers.IntegerField(
        min_value=1, max_value=2_147_483_647, allow_null=True, required=False,
        help_text="Защита. Обязательна только у брони.",
    )
    effects = ItemEffectSerializer(many=True, required=False)

    class Meta:
        model = ItemTemplate
        fields = ITEM_FIELDS

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(
            data,
            name=(str,),
            description=(str,),
            category=(str,),
            rarity=(str,),
            size=(str,),
            action_type=(str,),
            damage=(int, type(None)),
            defense=(int, type(None)),
            effects=(list,),
            is_active=(bool,),
        )
        return super().to_internal_value(data)

    def validate_effects(self, effects: list[EffectData]) -> list[EffectData]:
        if len({effect["code"] for effect in effects}) != len(effects):
            raise serializers.ValidationError("Коды эффектов предмета должны быть уникальными.")
        return effects

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        previous = getattr(self.instance, "category", None)
        category = attrs.get("category", previous)
        if category not in ItemCategory.values:
            if set(attrs) == {"is_active"}:
                return attrs
            raise serializers.ValidationError({"category": ["Выберите категорию."]})

        slot = {
            ItemCategory.WEAPON: "hands",
            ItemCategory.ARMOR: "body",
            ItemCategory.ACCESSORY: "accessory",
        }.get(category, "")
        if self.instance is None and category in (ItemCategory.WEAPON, ItemCategory.ARMOR):
            attrs.setdefault("size", ItemSize.LARGE)

        for field, owner, label in (
            ("damage", ItemCategory.WEAPON, "урон"),
            ("defense", ItemCategory.ARMOR, "защиту"),
        ):
            if category == owner:
                if attrs.get(field, getattr(self.instance, field, None)) is None:
                    raise serializers.ValidationError({field: [f"Укажите {label}."]})
            elif attrs.get(field) is not None:
                raise serializers.ValidationError({field: ["Не подходит для этой категории."]})
            else:
                attrs[field] = None

        attrs.update(
            equipment_slot=slot,
            is_equippable=bool(slot),
            is_usable=category == ItemCategory.CONSUMABLE,
        )
        return attrs

    def create(self, validated_data: dict[str, Any]) -> ItemTemplate:
        return save_item(None, **validated_data)

    def update(self, instance: ItemTemplate, validated_data: dict[str, Any]) -> ItemTemplate:
        return save_item(instance, **validated_data)


class ItemListQuerySerializer(ListQuerySerializer):
    category = serializers.ChoiceField(choices=ItemTemplate.Category.choices, required=False)
    rarity = serializers.ChoiceField(choices=ItemTemplate.Rarity.choices, required=False)
    is_usable = serializers.BooleanField(required=False)
    is_equippable = serializers.BooleanField(required=False)
    equipment_slot = serializers.ChoiceField(choices=("hands", "body", "accessory"), required=False)
    size = serializers.ChoiceField(choices=ItemSize.choices, required=False)
    action_type = serializers.ChoiceField(choices=ActionType.choices, required=False)
    is_archived = serializers.BooleanField(default=False, help_text="true — только архив.")
    ordering = ordering_field(
        "id", "name", "category", "rarity", "size", "action_type", "is_active", "created_at", "updated_at"
    )


class ItemPageSerializer(AdminPageSerializer):
    results = ItemSerializer(many=True)
