from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework.parsers import JSONParser
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from core.management_api import ACCESS_ERRORS, CONFLICT, DETAIL_ERRORS, INVALID
from users.authentication import SessionJWTAuthentication
from users.models import Role
from users.serializers import DetailErrorSerializer

from .game import game_list, play
from .game_serializers import GameListSerializer, GameMoveSerializer, GameStateSerializer

GAME_ERRORS = {
    401: ACCESS_ERRORS[401],
    403: OpenApiResponse(DetailErrorSerializer, description="Требуется роль STUDENT."),
}
STATE_RESPONSES = {
    200: GameStateSerializer, 404: DETAIL_ERRORS[404], 409: CONFLICT, **GAME_ERRORS,
}


class IsStudent(BasePermission):
    message = "Игра доступна ученикам."

    def has_permission(self, request: Request, view: APIView) -> bool:
        return request.user.is_authenticated and request.user.role.code == Role.Code.STUDENT


@method_decorator(never_cache, name="dispatch")
@extend_schema(tags=["Прохождение"])
class GameView(APIView):
    authentication_classes = [SessionJWTAuthentication]
    permission_classes = [IsStudent]
    parser_classes = [JSONParser]


class GameListView(GameView):
    @extend_schema(
        operation_id="game_list",
        summary="Назначения моих групп и общий баланс шагов",
        responses={200: GameListSerializer, **GAME_ERRORS},
    )
    def get(self, request: Request) -> Response:
        return Response(GameListSerializer(game_list(request.user.pk)).data)


class GameStateView(GameView):
    @extend_schema(summary="Моя позиция и открытые проходы", responses=STATE_RESPONSES)
    def get(self, request: Request, pk: int) -> Response:
        return Response(GameStateSerializer(play(request.user, pk)).data)


class GameMoveView(GameView):
    @extend_schema(
        summary="Сделать один шаг по текущей версии прохождения",
        request=GameMoveSerializer,
        responses={400: INVALID, **STATE_RESPONSES},
    )
    def post(self, request: Request, pk: int) -> Response:
        form = GameMoveSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        state = play(request.user, pk, **form.validated_data)
        return Response(GameStateSerializer(state).data)
