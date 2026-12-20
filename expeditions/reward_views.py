from drf_spectacular.utils import extend_schema
from rest_framework import serializers
from rest_framework.request import Request
from rest_framework.response import Response

from core.management_api import INVALID, StrictSerializer

from .game_views import GAME_ERRORS, GameView
from .rewards import status, sync


class RewardSerializer(serializers.Serializer):
    handle = serializers.CharField()
    active = serializers.BooleanField()
    solved = serializers.IntegerField()
    today = serializers.IntegerField()
    streak = serializers.IntegerField()
    record_days = serializers.IntegerField()
    multiplier_tenths = serializers.IntegerField()
    remainder_tenths = serializers.IntegerField()
    pending = serializers.BooleanField()
    retry_after = serializers.IntegerField()
    last_sync = serializers.DateTimeField(allow_null=True)
    error = serializers.CharField(allow_blank=True)


class RewardView(GameView):
    @extend_schema(summary="Мои начисления за решения Codeforces", responses={200: RewardSerializer, **GAME_ERRORS})
    def get(self, request: Request) -> Response:
        return Response(RewardSerializer(status(request.user)).data)


class SyncView(GameView):
    @extend_schema(summary="Проверить мои решения", request=None, responses={
        200: RewardSerializer, 400: INVALID, **GAME_ERRORS,
    })
    def post(self, request: Request) -> Response:
        # Нельзя прислать чужой хендл, дату решения или сумму начисления с клиента.
        StrictSerializer(data=request.data).is_valid(raise_exception=True)
        return Response(RewardSerializer(sync(request.user)).data)
