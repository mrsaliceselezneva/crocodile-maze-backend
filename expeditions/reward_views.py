from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from .game_views import GAME_ERRORS, GameView
from .rewards import status


class RewardSerializer(serializers.Serializer):
    handle = serializers.CharField(allow_blank=True)
    active = serializers.BooleanField()
    steps = serializers.IntegerField()
    coins = serializers.IntegerField()
    points = serializers.IntegerField(min_value=0, help_text="Текущий остаток баллов развития после всех трат.")
    solved = serializers.IntegerField()
    yesterday = serializers.IntegerField()
    earned = serializers.IntegerField(allow_null=True, help_text="Шаги и столько же баллов развития за settled_day.")
    settled_day = serializers.DateField(allow_null=True)
    streak = serializers.IntegerField()
    record_days = serializers.IntegerField()
    multiplier_tenths = serializers.IntegerField()
    remainder_tenths = serializers.IntegerField()
    pending = serializers.BooleanField()
    last_sync = serializers.DateTimeField(allow_null=True)
    error = serializers.CharField(allow_blank=True)


class RewardView(GameView):
    @extend_schema(
        summary="Мои шаги, золото, баллы развития и ночные начисления",
        responses={200: RewardSerializer, **GAME_ERRORS},
    )
    def get(self, request: Request) -> Response:
        return Response(RewardSerializer(status(request.user)).data)
