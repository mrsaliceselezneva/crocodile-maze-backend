from typing import Any

from django.urls import reverse
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from catalog.serializers import PLAYABLE_CATEGORIES, ItemSerializer, check_json_types
from core.management_api import StrictSerializer
from expeditions.progress import CompanionKind

from .companions import OPERATIONS
from .models import BAG, FIXED_SLOTS, CompanionItem, InventoryItem
from .rules import destinations, is_bag, playable_snapshot


SNAPSHOT_CATEGORIES = [*PLAYABLE_CATEGORIES, "CONSUMABLE", "TENT"]


class SnapshotSerializer(ItemSerializer):
    category = serializers.ChoiceField(choices=SNAPSHOT_CATEGORIES, read_only=True)
    id = serializers.IntegerField(allow_null=True, read_only=True)
    illustration = serializers.CharField(allow_null=True, read_only=True)

    class Meta(ItemSerializer.Meta):
        fields = (
            "id", "name", "description", "image", "illustration", "category", "size",
            "rarity", "action_type", "damage", "defense", "effects", "hands_required",
            "fits_in_pocket", "allowed_stats", "armor_part", "magic_effect", "mana_cost",
        )
        read_only_fields = fields


class InventoryItemSerializer(serializers.ModelSerializer):
    item = serializers.SerializerMethodField()
    destinations = serializers.ListField(child=serializers.CharField(), read_only=True)
    bag_ranges = serializers.ListField(
        child=serializers.ListField(child=serializers.IntegerField(), min_length=2, max_length=2),
        required=False, help_text="Дополнительные диапазоны доступных начальных ячеек включительно.",
    )

    class Meta:
        model = InventoryItem
        fields = ("id", "slot", "item", "destinations", "bag_ranges")
        read_only_fields = fields

    def to_representation(self, entry: InventoryItem | CompanionItem) -> dict[str, Any]:
        data = super().to_representation(entry)
        if self.context.get("in_battle") or isinstance(entry, CompanionItem):
            return {**data, "destinations": []}
        data["destinations"], ranges = destinations(self.context["items"], entry, self.context["bag_slots"])
        if ranges:
            data["bag_ranges"] = ranges
        return data

    @extend_schema_field(SnapshotSerializer)
    def get_item(self, entry: InventoryItem | CompanionItem) -> dict[str, Any]:
        url = None
        if entry.image:
            route = "companion-image" if isinstance(entry, CompanionItem) else "inventory-image"
            url = reverse(route, kwargs={"pk": entry.pk})
            url = self.context["request"].build_absolute_uri(url)
        return {**playable_snapshot(entry.snapshot), "image": url}


class CompanionInventorySerializer(serializers.Serializer):
    kind = serializers.ChoiceField(choices=CompanionKind.choices, allow_blank=True)
    items = InventoryItemSerializer(many=True)
    pending_loot = serializers.BooleanField()
    equip = serializers.ListField(child=serializers.IntegerField(), help_text="Предметы героя для рук скелета.")
    pack = serializers.ListField(child=serializers.IntegerField(), help_text="Предметы героя для рюкзака компаньона.")
    take = serializers.ListField(child=serializers.IntegerField(), help_text="Предметы компаньона для возврата герою.")


class InventorySerializer(serializers.Serializer):
    items = InventoryItemSerializer(many=True)
    companion = CompanionInventorySerializer(required=False)
    bag_slots = serializers.IntegerField(min_value=len(BAG), help_text="Ячейки рюкзака с учётом постоянной силы.")
    in_battle = serializers.BooleanField(required=False, help_text="В бою инвентарь доступен для просмотра.")


class TransferSerializer(StrictSerializer):
    id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    operation = serializers.ChoiceField(choices=OPERATIONS)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(data, id=(int,), operation=(str,))
        return super().to_internal_value(data)


class DiscardSerializer(StrictSerializer):
    id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(data, id=(int,))
        return super().to_internal_value(data)


class MoveSerializer(StrictSerializer):
    id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    slot = serializers.CharField(max_length=16, trim_whitespace=False, help_text="Место экипировки или bag_N.")

    def validate_slot(self, value: str) -> str:
        if value not in FIXED_SLOTS and not is_bag(value):
            raise serializers.ValidationError("Такой ячейки нет.")
        return value

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(data, id=(int,), slot=(str,))
        return super().to_internal_value(data)
