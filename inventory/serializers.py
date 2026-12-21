from typing import Any

from django.urls import reverse
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from catalog.serializers import PLAYABLE_CATEGORIES, ItemSerializer, check_json_types
from core.management_api import StrictSerializer

from .models import SLOTS, InventoryItem
from .rules import destinations, playable_snapshot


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
    destinations = serializers.SerializerMethodField()

    class Meta:
        model = InventoryItem
        fields = ("id", "slot", "item", "destinations")
        read_only_fields = fields

    def get_destinations(self, entry: InventoryItem) -> list[str]:
        if self.context.get("in_battle"):
            return []
        return destinations(self.context["items"], entry)

    @extend_schema_field(SnapshotSerializer)
    def get_item(self, entry: InventoryItem) -> dict[str, Any]:
        url = None
        if entry.image:
            url = reverse("inventory-image", kwargs={"pk": entry.pk})
            url = self.context["request"].build_absolute_uri(url)
        return {**playable_snapshot(entry.snapshot), "image": url}


class InventorySerializer(serializers.Serializer):
    items = InventoryItemSerializer(many=True)
    in_battle = serializers.BooleanField(required=False, help_text="В бою инвентарь доступен для просмотра.")


class DiscardSerializer(StrictSerializer):
    id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(data, id=(int,))
        return super().to_internal_value(data)


class MoveSerializer(StrictSerializer):
    id = serializers.IntegerField(min_value=1, max_value=2**63 - 1)
    slot = serializers.ChoiceField(choices=SLOTS)

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(data, id=(int,), slot=(str,))
        return super().to_internal_value(data)
