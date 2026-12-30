from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from core.management_api import CONFLICT, INVALID, StrictSerializer
from maze.serializers import JsonInteger
from users.serializers import PositivePageField

from .game_views import GAME_ERRORS, GameView
from .stats import MAX_STAT, UPGRADES, stats_state, upgrade


class StatsQuerySerializer(serializers.Serializer):
    assignment_id = PositivePageField(
        min_value=1, max_value=2**63 - 1, required=False,
        help_text="ID назначения лабиринта в группе.",
    )


def stats_assignment(request: Request) -> int | None:
    if len(request.query_params.getlist("assignment_id")) > 1:
        raise serializers.ValidationError({"assignment_id": ["Укажите назначение один раз."]})
    query = StatsQuerySerializer(data=request.query_params)
    query.is_valid(raise_exception=True)
    return query.validated_data.get("assignment_id")


class UpgradeCostsSerializer(serializers.Serializer):
    strength = serializers.IntegerField(min_value=5)
    dexterity = serializers.IntegerField(min_value=5)
    intellect = serializers.IntegerField(min_value=5)
    max_health = serializers.IntegerField(min_value=6)
    max_mana = serializers.IntegerField(min_value=6)


class StudentStatsReadSerializer(serializers.Serializer):
    strength = serializers.IntegerField(min_value=1, max_value=MAX_STAT)
    dexterity = serializers.IntegerField(min_value=1, max_value=MAX_STAT)
    intellect = serializers.IntegerField(min_value=1, max_value=MAX_STAT)
    max_health = serializers.IntegerField(min_value=5, max_value=MAX_STAT, help_text="Без бонусов экипировки.")
    max_mana = serializers.IntegerField(min_value=5, max_value=MAX_STAT)
    mana = serializers.IntegerField(min_value=0, allow_null=True)
    mana_limit = serializers.IntegerField(min_value=1)
    health = serializers.IntegerField(min_value=0, allow_null=True, help_text="Остаток здоровья на выбранной карте.")
    health_limit = serializers.IntegerField(min_value=1, help_text="Максимум с учётом экипировки.")
    points = serializers.IntegerField(min_value=0)
    in_battle = serializers.BooleanField()


class StudentStatsSerializer(StudentStatsReadSerializer):
    costs = UpgradeCostsSerializer(help_text="Цена следующего улучшения каждой характеристики в баллах развития.")
    revision = serializers.IntegerField(min_value=0)


class UpgradeStatSerializer(StrictSerializer):
    stat = serializers.ChoiceField(choices=list(UPGRADES))
    revision = JsonInteger(min_value=0, max_value=2**63 - 1, help_text="Версия характеристик игрока.")


class StudentStatsView(GameView):
    @extend_schema(
        summary="Мои характеристики и баллы развития",
        parameters=[StatsQuerySerializer],
        responses={200: StudentStatsSerializer, 400: INVALID, **GAME_ERRORS},
    )
    def get(self, request: Request) -> Response:
        return Response(StudentStatsSerializer(stats_state(request.user.pk, stats_assignment(request))).data)

    @extend_schema(
        summary="Улучшить характеристику за баллы развития",
        description=(
            "Цена равна 5 + целой части от деления базовой характеристики на 5. "
            "Любая характеристика, включая здоровье и ману, растёт на 1."
        ),
        request=UpgradeStatSerializer,
        parameters=[StatsQuerySerializer],
        responses={200: StudentStatsSerializer, 400: INVALID, 409: CONFLICT, **GAME_ERRORS},
    )
    def post(self, request: Request) -> Response:
        form = UpgradeStatSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        result = upgrade(request.user, assignment_id=stats_assignment(request), **form.validated_data)
        return Response(StudentStatsSerializer(result).data)
