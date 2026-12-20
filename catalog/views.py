from typing import Any

from django.db import transaction
from django.db.models import Q, QuerySet
from django.http import FileResponse
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema, extend_schema_view
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response

from core.management_api import (
    ACCESS_ERRORS,
    CONFLICT,
    DETAIL_ERRORS,
    INVALID,
    AdminViewSet,
    StateConflict,
    order_rows,
)

from .images import ImageNegotiation, ImageUploadSerializer, read_image, replace_image
from .models import ItemTemplate
from .serializers import (
    ItemListQuerySerializer,
    ItemPageSerializer,
    ItemSerializer,
    ItemWriteSerializer,
)
from .services import delete_item_permanently, set_archive_status

EDIT_RESPONSES = {200: ItemSerializer, 400: INVALID, 409: CONFLICT, **DETAIL_ERRORS}
EMPTY_RESPONSES = {204: None, **DETAIL_ERRORS}
EFFECTS = "Переданный список effects заменяет все эффекты. Пустой список очищает их. Без поля effects прежние эффекты сохраняются."


@extend_schema(tags=["Каталог предметов"])
@extend_schema_view(
    list=extend_schema(
        summary="Шаблоны предметов",
        description="Поиск по названию и описанию. По умолчанию архив скрыт.",
        parameters=[ItemListQuerySerializer],
        responses={200: ItemPageSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    retrieve=extend_schema(
        summary="Карточка шаблона, включая архивный",
        responses={200: ItemSerializer, **DETAIL_ERRORS},
    ),
    create=extend_schema(
        summary="Создать шаблон предмета",
        description=(
            "Маленькое оружие занимает любую одну руку, большое — обе. "
            "Только маленькие предметы помещаются в карман. Тип действия QUICK или FULL. "
            "Для оружия обязателен урон, для брони — защита. "
            "Коды эффектов уникальны внутри шаблона. Изображение добавляется через PUT image/."
        ),
        request=ItemWriteSerializer,
        responses={201: ItemSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    update=extend_schema(
        summary="Обновить шаблон",
        description=EFFECTS,
        request=ItemWriteSerializer,
        responses=EDIT_RESPONSES,
    ),
    partial_update=extend_schema(
        summary="Изменить отдельные поля шаблона",
        description=EFFECTS,
        request=ItemWriteSerializer,
        responses=EDIT_RESPONSES,
    ),
)
class ItemViewSet(AdminViewSet):
    queryset = ItemTemplate.objects.prefetch_related("effects")
    serializer_class = ItemSerializer
    list_serializer_class = ItemSerializer
    write_serializer_class = ItemWriteSerializer
    query_serializer_class = ItemListQuerySerializer

    def list_rows(self, params: dict[str, Any]) -> QuerySet[ItemTemplate]:
        keys = (
            "category",
            "rarity",
            "is_active",
            "is_archived",
            "is_usable",
            "is_equippable",
            "equipment_slot",
            "size",
            "action_type",
        )
        rows = self.get_queryset().filter(**{key: params[key] for key in keys if key in params})
        if term := params["search"]:
            rows = rows.filter(Q(name__icontains=term) | Q(description__icontains=term))
        return order_rows(rows, params["ordering"])

    def get_editable_object(self) -> ItemTemplate:
        item: ItemTemplate = self.get_object()
        if item.is_archived:
            raise StateConflict("Сначала восстановите шаблон из архива.")
        return item

    @extend_schema(
        summary="Архивировать шаблон и сохранить его данные", responses=EMPTY_RESPONSES
    )
    @transaction.atomic
    def destroy(self, request: Request, pk: int) -> Response:
        set_archive_status(self.get_object(), archived=True)
        return Response(status=204)

    @extend_schema(
        summary="Удалить шаблон навсегда",
        description=(
            "Удаляет предмет из каталога или архива вместе с эффектами. "
            "Изображение удаляется, если его не используют другие предметы."
        ),
        request=None,
        responses=EMPTY_RESPONSES,
    )
    @action(detail=True, methods=["delete"])
    @transaction.atomic
    def permanent(self, request: Request, pk: int) -> Response:
        delete_item_permanently(self.get_object())
        return Response(status=204)

    @extend_schema(summary="Перенести шаблон в архив", request=None, responses=EMPTY_RESPONSES)
    @action(detail=True, methods=["post"])
    def archive(self, request: Request, pk: int) -> Response:
        return self.destroy(request, pk)

    @extend_schema(
        summary="Восстановить шаблон без автоматической активации",
        request=None,
        responses=EMPTY_RESPONSES,
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def restore(self, request: Request, pk: int) -> Response:
        set_archive_status(self.get_object(), archived=False)
        return Response(status=204)

    @extend_schema(
        methods=["GET"],
        summary="Скачать изображение предмета",
        responses={
            **{(200, f"image/{fmt}"): OpenApiTypes.BINARY for fmt in ("png", "jpeg", "webp")},
            **DETAIL_ERRORS,
            406: OpenApiResponse(
                OpenApiTypes.OBJECT, description="Формат файла не соответствует Accept."
            ),
        },
    )
    @extend_schema(
        methods=["PUT"],
        summary="Загрузить или заменить изображение",
        description="Один файл PNG, JPEG или WebP до 5 МиБ и 4096 × 4096 пикселей.",
        request=ImageUploadSerializer,
        responses=EDIT_RESPONSES,
    )
    @extend_schema(
        methods=["DELETE"],
        summary="Снять изображение с шаблона",
        responses={**EMPTY_RESPONSES, 409: CONFLICT},
    )
    @action(
        detail=True,
        methods=["get", "put", "delete"],
        parser_classes=[MultiPartParser],
        content_negotiation_class=ImageNegotiation,
    )
    def image(self, request: Request, pk: int) -> FileResponse | Response:
        if request.method in {"GET", "HEAD"}:
            return read_image(self.get_object().image, request)
        with transaction.atomic():
            item = self.get_editable_object()
            if request.method == "DELETE":
                replace_image(item, None)
                return Response(status=204)
            form = ImageUploadSerializer(data=request.data)
            form.is_valid(raise_exception=True)
            replace_image(item, form.validated_data["image"])
        return Response(self.get_serializer(item).data)
