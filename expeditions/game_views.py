from django.http import FileResponse
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework.parsers import JSONParser
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from catalog.images import ImageNegotiation, read_image
from core.management_api import ACCESS_ERRORS, CONFLICT, DETAIL_ERRORS, INVALID, StrictSerializer
from users.authentication import SessionJWTAuthentication
from users.models import Role
from users.serializers import DetailErrorSerializer

from .game import game_list, play, visible_image
from .game_serializers import (
    GameActionSerializer, GameListSerializer, GameMoveSerializer, GameStateSerializer, SquadCommandSerializer,
)
from .players import PLAYER_ROLES

GAME_ERRORS = {
    401: ACCESS_ERRORS[401],
    403: OpenApiResponse(DetailErrorSerializer, description="Требуется роль STUDENT, TEACHER или ADMIN."),
}
STUDENT_ERRORS = {
    401: ACCESS_ERRORS[401],
    403: OpenApiResponse(DetailErrorSerializer, description="Требуется роль STUDENT."),
}
STATE_RESPONSES = {
    200: GameStateSerializer, 404: DETAIL_ERRORS[404], 409: CONFLICT, **GAME_ERRORS,
}


class IsStudent(BasePermission):
    message = "Это действие доступно только ученикам."

    def has_permission(self, request: Request, view: APIView) -> bool:
        return request.user.is_authenticated and request.user.role.code == Role.Code.STUDENT


class IsPlayer(BasePermission):
    message = "Игра доступна ученикам, учителям и администраторам."

    def has_permission(self, request: Request, view: APIView) -> bool:
        return request.user.is_authenticated and request.user.role.code in PLAYER_ROLES


@method_decorator(never_cache, name="dispatch")
@extend_schema(tags=["Прохождение"])
class GameView(APIView):
    authentication_classes = [SessionJWTAuthentication]
    permission_classes = [IsPlayer]
    parser_classes = [JSONParser]


class GameListView(GameView):
    @extend_schema(
        operation_id="game_list",
        summary="Игровая очередь ученика или личные карты сотрудника и баланс шагов",
        responses={200: GameListSerializer, **GAME_ERRORS},
    )
    def get(self, request: Request) -> Response:
        return Response(GameListSerializer(game_list(request.user)).data)


class GameStateView(GameView):
    @extend_schema(summary="Моя позиция и открытые проходы", responses=STATE_RESPONSES)
    def get(self, request: Request, pk: int) -> Response:
        return Response(GameStateSerializer(play(request.user, pk)).data)


class GameStartView(GameView):
    @extend_schema(
        summary="Начать прохождение и один раз получить стартовые шаги",
        request=None, responses={400: INVALID, **STATE_RESPONSES},
    )
    def post(self, request: Request, pk: int) -> Response:
        StrictSerializer(data=request.data).is_valid(raise_exception=True)
        return Response(GameStateSerializer(play(request.user, pk, entering=True)).data)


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


class GameActionView(GameView):
    @extend_schema(
        summary="Действие в бою, обмен из кармана, зелье, сундук, костёр, торговля или добыча",
        request=GameActionSerializer,
        responses={400: INVALID, **STATE_RESPONSES},
    )
    def post(self, request: Request, pk: int) -> Response:
        form = GameActionSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        return Response(GameStateSerializer(play(request.user, pk, **form.validated_data)).data)


class SquadView(GameView):
    permission_classes = [IsStudent]

    @extend_schema(
        summary="Управление отрядом, выбор лидера, голосование, пометки и передача предметов",
        request=SquadCommandSerializer, responses={400: INVALID, **STATE_RESPONSES, **STUDENT_ERRORS},
    )
    def post(self, request: Request, pk: int) -> Response:
        form = SquadCommandSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        state = play(request.user, pk, squad_command=data["action"], revision=data["revision"],
                     target_id=data.get("student_id"), item_id=data.get("item_id"), note=data.get("note"))
        return Response(GameStateSerializer(state).data)


class GameImageView(GameView):
    content_negotiation_class = ImageNegotiation

    @extend_schema(
        summary="Изображение текущего противника, товара или выпавшей вещи",
        responses={
            **{(200, f"image/{fmt}"): OpenApiTypes.BINARY for fmt in ("png", "jpeg", "webp")},
            **GAME_ERRORS, 404: DETAIL_ERRORS[404],
            406: OpenApiResponse(OpenApiTypes.OBJECT, description="Формат недоступен."),
        },
    )
    def get(self, request: Request, pk: int, item_id: int | None = None) -> FileResponse:
        return read_image(visible_image(request.user, pk, item_id), request)
