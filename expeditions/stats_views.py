from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from core.management_api import CONFLICT, INVALID, StrictSerializer
from maze.serializers import JsonInteger

from .game_views import GAME_ERRORS, GameView
from .stats import UPGRADE_COST, UPGRADES, stats_state, upgrade


class StudentStatsSerializer(serializers.Serializer):
    strength = serializers.IntegerField(min_value=1, max_value=6)
    dexterity = serializers.IntegerField(min_value=1, max_value=6)
    intellect = serializers.IntegerField(min_value=1, max_value=6)
    max_health = serializers.IntegerField(min_value=10, max_value=20, help_text="Без бонусов экипировки.")
    points = serializers.IntegerField(min_value=0)
    revision = serializers.IntegerField(min_value=0)
    in_battle = serializers.BooleanField()


class UpgradeStatSerializer(StrictSerializer):
    stat = serializers.ChoiceField(choices=list(UPGRADES))
    revision = JsonInteger(min_value=0, max_value=2**63 - 1, help_text="Версия характеристик ученика.")


class StudentStatsView(GameView):
    @extend_schema(
        summary="Мои характеристики и баллы развития",
        responses={200: StudentStatsSerializer, **GAME_ERRORS},
    )
    def get(self, request: Request) -> Response:
        return Response(StudentStatsSerializer(stats_state(request.user.pk)).data)

    @extend_schema(
        summary=f"Улучшить характеристику за {UPGRADE_COST} баллов развития",
        request=UpgradeStatSerializer,
        responses={200: StudentStatsSerializer, 400: INVALID, 409: CONFLICT, **GAME_ERRORS},
    )
    def post(self, request: Request) -> Response:
        form = UpgradeStatSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        result = upgrade(request.user, **form.validated_data)
        return Response(StudentStatsSerializer(result).data)
