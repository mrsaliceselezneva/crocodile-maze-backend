from rest_framework import serializers

from catalog.serializers import MonsterSerializer
from core.management_api import StrictSerializer
from maze.models import ObjectType
from maze.serializers import JsonInteger

from .game_rules import DIRECTION_CHOICES, GAME_ZONE


class GameMoveSerializer(StrictSerializer):
    direction = serializers.ChoiceField(choices=DIRECTION_CHOICES)
    revision = JsonInteger(min_value=0, max_value=2**63 - 1)


class GameSummarySerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="ID назначения карты группе.")
    group_id = serializers.IntegerField()
    group_name = serializers.CharField()
    code = serializers.CharField()
    width = serializers.IntegerField()
    height = serializers.IntegerField()
    path_length = serializers.IntegerField()
    moves = serializers.IntegerField()
    finished_at = serializers.DateTimeField(allow_null=True)
    winner = serializers.CharField(allow_null=True)
    won_at = serializers.DateTimeField(allow_null=True)
    closes_at = serializers.DateTimeField(
        allow_null=True, default_timezone=GAME_ZONE, help_text="Полночь по Москве после первой победы."
    )
    closed = serializers.BooleanField()
    locked = serializers.BooleanField(help_text="Сначала заверши предыдущую карту этой группы.")


class GameListSerializer(serializers.Serializer):
    steps = serializers.IntegerField()
    results = GameSummarySerializer(many=True)


class EncounterSerializer(MonsterSerializer):
    # Ученику нужны только характеристики встречи, без административных ссылок и ID.
    class Meta(MonsterSerializer.Meta):
        fields = (
            "name", "kind", "health", "defense", "coins", "attacks",
            "drop_item_name", "drop_chance", "drop_item_available",
        )
        read_only_fields = fields


class GameStateSerializer(GameSummarySerializer):
    steps = serializers.IntegerField()
    revision = serializers.IntegerField()
    position = serializers.IntegerField()
    checkpoint = serializers.IntegerField(allow_null=True)
    directions = serializers.ListField(child=serializers.ChoiceField(choices=DIRECTION_CHOICES))
    cell = serializers.ChoiceField(choices=[*ObjectType.values, "EMPTY"])
    visited = serializers.ListField(child=serializers.IntegerField())
    visited_exits = serializers.ListField(
        child=serializers.IntegerField(min_value=0, max_value=15),
        help_text="В порядке visited. Биты открытых выходов вверх 1, вниз 2, влево 4, вправо 8.",
    )
    event = serializers.ChoiceField(choices=["MOVE", "CAMP", "FINISH"], allow_null=True)
    encounter = EncounterSerializer(allow_null=True)
