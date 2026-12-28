from django.db import transaction
from django.http import FileResponse
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema
from rest_framework.parsers import JSONParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from catalog.images import ImageNegotiation, read_image
from catalog.models import ItemCategory
from core.management_api import CONFLICT, DETAIL_ERRORS, INVALID
from expeditions.game_views import GAME_ERRORS, IsPlayer
from users.authentication import SessionJWTAuthentication
from users.serializers import DetailErrorSerializer

from .companions import companion_state, transfer
from .models import CompanionItem, InventoryItem
from .serializers import DiscardSerializer, InventorySerializer, MoveSerializer, TransferSerializer
from .services import discard_item, get_items, in_combat, move_item, player_bag_slots


def inventory_response(request: Request, items: list[InventoryItem]) -> Response:
    data = {"items": items, "bag_slots": player_bag_slots(request.user.pk)}
    if in_combat(request.user.pk):
        data["in_battle"] = True
    if companion := companion_state(request.user.pk, items, data["bag_slots"], data.get("in_battle", False)):
        data["companion"] = companion
    return Response(InventorySerializer(data, context={"request": request, **data}).data)


@extend_schema(tags=["Инвентарь"])
class PlayerView(APIView):
    authentication_classes = [SessionJWTAuthentication]
    permission_classes = [IsPlayer]
    parser_classes = [JSONParser]


class InventoryView(PlayerView):
    @extend_schema(
        summary="Свой рюкзак и экипировка",
        responses={200: InventorySerializer, **GAME_ERRORS},
    )
    @transaction.atomic
    def get(self, request: Request) -> Response:
        items = get_items(request.user.pk)
        return inventory_response(request, items)


class CompanionTransferView(PlayerView):
    @extend_schema(
        summary="Передать предмет компаньону или забрать его вне боя",
        request=TransferSerializer,
        responses={
            200: InventorySerializer, 400: INVALID, 404: DETAIL_ERRORS[404],
            409: CONFLICT, **GAME_ERRORS,
        },
    )
    @transaction.atomic
    def post(self, request: Request) -> Response:
        form = TransferSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        items = transfer(request.user.pk, data["id"], data["operation"])
        return inventory_response(request, items)


class MoveView(PlayerView):
    @extend_schema(
        summary="Переместить свой предмет или обменять предметы местами",
        request=MoveSerializer,
        responses={
            200: InventorySerializer, 400: INVALID, 404: DETAIL_ERRORS[404],
            409: CONFLICT, **GAME_ERRORS,
        },
    )
    def post(self, request: Request) -> Response:
        form = MoveSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        data = form.validated_data
        items = move_item(request.user.pk, data["id"], data["slot"])
        return inventory_response(request, items)


class DiscardView(PlayerView):
    @extend_schema(
        summary="Выбросить свой предмет вне боя",
        request=DiscardSerializer,
        responses={
            200: InventorySerializer, 400: INVALID, **GAME_ERRORS, 404: DETAIL_ERRORS[404],
            409: CONFLICT,
        },
    )
    def post(self, request: Request) -> Response:
        form = DiscardSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        return inventory_response(request, discard_item(request.user.pk, form.validated_data["id"]))


class InventoryImageView(PlayerView):
    content_negotiation_class = ImageNegotiation
    model = InventoryItem

    @extend_schema(
        summary="Изображение своего экземпляра",
        responses={
            **{(200, f"image/{fmt}"): OpenApiTypes.BINARY for fmt in ("png", "jpeg", "webp")},
            **GAME_ERRORS,
            404: DETAIL_ERRORS[404],
            406: OpenApiResponse(OpenApiTypes.OBJECT, description="Формат недоступен."),
        },
    )
    def get(self, request: Request, pk: int) -> FileResponse:
        entries = self.model.objects.exclude(snapshot__category=ItemCategory.ACCESSORY)
        entry = get_object_or_404(entries, inventory_id=request.user.pk, pk=pk)
        return read_image(entry.image, request)


class CompanionImageView(InventoryImageView):
    model = CompanionItem
