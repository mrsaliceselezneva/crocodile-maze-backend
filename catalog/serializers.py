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

from .models import ItemTemplate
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
    code = serializers.SlugField(max_length=64)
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
    "max_stack",
    "is_usable",
    "is_equippable",
    "equipment_slot",
    "effects",
    "is_active",
)


class ItemSerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()
    effects = ItemEffectSerializer(many=True, read_only=True)

    class Meta:
        model = ItemTemplate
        fields = ("id", *ITEM_FIELDS, "image", "is_archived", "created_at", "updated_at")
        read_only_fields = fields

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_image(self, obj: ItemTemplate) -> str | None:
        if not obj.image:
            return None
        url = reverse("admin-item-image", kwargs={"pk": obj.pk})
        request = self.context.get("request")
        return request.build_absolute_uri(url) if request is not None else url


class ItemWriteSerializer(StrictModelSerializer):
    max_stack = serializers.IntegerField(min_value=1, max_value=2_147_483_647, required=False)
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
            max_stack=(int,),
            is_usable=(bool,),
            is_equippable=(bool,),
            equipment_slot=(str,),
            effects=(list,),
            is_active=(bool,),
        )
        return super().to_internal_value(data)

    def validate_effects(self, effects: list[EffectData]) -> list[EffectData]:
        if len({effect["code"] for effect in effects}) != len(effects):
            raise serializers.ValidationError("Коды эффектов предмета должны быть уникальными.")
        return effects

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        equippable = attrs.get("is_equippable", getattr(self.instance, "is_equippable", False))
        slot = attrs.get("equipment_slot", getattr(self.instance, "equipment_slot", ""))
        if equippable != bool(slot):
            message = "Укажите слот экипировки." if equippable else "Очистите слот экипировки."
            raise serializers.ValidationError({"equipment_slot": [message]})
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
    equipment_slot = serializers.SlugField(required=False, max_length=64)
    is_archived = serializers.BooleanField(default=False, help_text="true — только архив.")
    ordering = ordering_field(
        "id", "name", "category", "rarity", "max_stack", "is_active", "created_at", "updated_at"
    )


class ItemPageSerializer(AdminPageSerializer):
    results = ItemSerializer(many=True)
