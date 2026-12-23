from typing import Any

from django.db import transaction
from django.db.models import Case, Count, OuterRef, ProtectedError, Q, QuerySet, When
from django.db.models.functions import Coalesce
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
    IsMazeEditor,
    StateConflict,
    order_rows,
)
from users.models import Role

from .images import ImageNegotiation, ImageUploadSerializer, read_image, replace_image
from .models import PLAYABLE_CATEGORIES, ItemCategory, ItemEffect, ItemTemplate, MonsterIntelligence, MonsterTemplate
from .serializers import (
    ItemListQuerySerializer,
    ItemPageSerializer,
    ItemSerializer,
    ItemWriteSerializer,
    MonsterListQuerySerializer,
    MonsterPageSerializer,
    MonsterSerializer,
    MonsterWriteSerializer,
)
from .services import delete_template_permanently, set_archive_status

ITEM_EDIT_RESPONSES = {200: ItemSerializer, 400: INVALID, 409: CONFLICT, **DETAIL_ERRORS}
MONSTER_EDIT_RESPONSES = {200: MonsterSerializer, 400: INVALID, 409: CONFLICT, **DETAIL_ERRORS}
EMPTY_RESPONSES = {204: None, **DETAIL_ERRORS}
EFFECTS = "Переданный список effects заменяет все эффекты. Пустой список очищает их. Без поля effects прежние эффекты сохраняются."


class TemplateViewSet(AdminViewSet):
    filters: tuple[str, ...]

    def list_rows(self, params: dict[str, Any]) -> QuerySet:
        rows = self.get_queryset().filter(**{key: params[key] for key in self.filters if key in params})
        if term := params["search"]:
            rows = rows.filter(Q(name__icontains=term) | Q(description__icontains=term))
        return order_rows(rows, params["ordering"])

    def get_editable_object(self) -> ItemTemplate | MonsterTemplate:
        item = self.get_object()
        if item.is_archived:
            raise StateConflict("Сначала восстановите шаблон из архива.")
        return item

    @extend_schema(
        summary="Архивировать шаблон и сохранить его данные", responses={**EMPTY_RESPONSES, 409: CONFLICT}
    )
    @transaction.atomic
    def destroy(self, request: Request, pk: int) -> Response:
        set_archive_status(self.get_object(), archived=True)
        return Response(status=204)

    @extend_schema(
        summary="Удалить шаблон навсегда",
        description=(
            "Удаляет шаблон и его данные. Если на него ссылается другой шаблон, "
            "операция недоступна. Файл без других владельцев удаляется."
        ),
        request=None,
        responses={**EMPTY_RESPONSES, 409: CONFLICT},
    )
    @action(detail=True, methods=["delete"])
    @transaction.atomic
    def permanent(self, request: Request, pk: int) -> Response:
        template = self.get_object()
        try:
            delete_template_permanently(template)
        except ProtectedError:
            if isinstance(template, MonsterTemplate):
                raise StateConflict("Сначала уберите монстра из лабиринтов.") from None
            raise StateConflict(
                "Этот предмет выбран наградой мимика или босса. Сначала измените награду."
            ) from None
        return Response(status=204)

    @extend_schema(summary="Перенести шаблон в архив", request=None, responses={**EMPTY_RESPONSES, 409: CONFLICT})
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
        summary="Скачать изображение шаблона",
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
            "Оружие и щиты занимают одну руку при размере SMALL и обе при размере LARGE. "
            "В карман помещаются маленькие предметы, кроме свитков. Тип действия QUICK или FULL. "
            "Оружию и атакующему свитку нужен урон, броне и щиту нужна защита. "
            "У вспомогательных свитков урон равен нулю, броска нет. "
            "Свиток требует маны и не тратит действия, в каталоге хранится как QUICK. "
            "На экипировке для magic_effect нужен положительный mana_cost. "
            "В allowed_stats оружия можно выбрать силу, ловкость и интеллект без повторов. "
            "Коды эффектов уникальны внутри шаблона. Изображение добавляется через PUT image/."
        ),
        request=ItemWriteSerializer,
        responses={201: ItemSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    update=extend_schema(
        summary="Обновить шаблон",
        description=EFFECTS,
        request=ItemWriteSerializer,
        responses=ITEM_EDIT_RESPONSES,
    ),
    partial_update=extend_schema(
        summary="Изменить отдельные поля шаблона",
        description=EFFECTS,
        request=ItemWriteSerializer,
        responses=ITEM_EDIT_RESPONSES,
    ),
    image=extend_schema(methods=["PUT"], responses=ITEM_EDIT_RESPONSES),
)
class ItemViewSet(TemplateViewSet):
    queryset = ItemTemplate.objects.exclude(
        category__in=(ItemCategory.ACCESSORY, ItemCategory.CONSUMABLE),
    ).prefetch_related("effects")
    serializer_class = ItemSerializer
    list_serializer_class = ItemSerializer
    write_serializer_class = ItemWriteSerializer
    query_serializer_class = ItemListQuerySerializer
    filters = (
        "category", "rarity", "is_active", "is_archived", "is_usable", "is_equippable",
        "equipment_slot", "size", "action_type",
    )

    def list_rows(self, params: dict[str, Any]) -> QuerySet[ItemTemplate]:
        rows = super().list_rows(params)
        if params.get("boss_reward"):
            return rows.filter(category__in=PLAYABLE_CATEGORIES, is_active=True, is_archived=False)
        return rows


ACTIONS = (
    "Мимик всегда статичен (STATIC). В attacks нужно хотя бы одно действие с уроном "
    "(DAMAGE, COLD_DAMAGE, FIRE, POISON или DRAIN). Доступны также защита (DEFENSE) и лечение (HEAL). "
    "У монстров и мимиков strength, dexterity и intellect — положительные целые числа, по умолчанию 1. "
    "Для приёмов с уроном allowed_stats задаёт допустимые характеристики без повторов. "
    "Скорость speed равна 1 для быстрого действия и 2 для полного. "
    "Изначально действия равновероятны. Игра меняет шансы автоматически. "
    "Радиус radius для MOBILE, SMART и BOSS от 1 клетки, по умолчанию 3. У STATIC и мимиков он равен 0. "
    "Для босса (MONSTER, BOSS) обязательны points от 1 и активный игровой предмет drop_item_id. "
    "Интеллект босса intellect от 10. Если при повышении его не указать, игра поднимет его до 10 или сохранит большее значение. "
    "Босс патрулирует без погони, учится между боями и имеет четыре единицы действий за ход. "
    "Описание description необязательно. Действия можно повторять. "
    "Переданный список действий заменяет все предыдущие."
)


@extend_schema(tags=["Каталог монстров"])
@extend_schema_view(
    list=extend_schema(
        summary="Шаблоны монстров",
        description=(
            "Поиск по названию и описанию. По умолчанию архив скрыт. "
            "Учителю для редактора доступны только активные монстры вне архива, без права записи."
        ),
        parameters=[MonsterListQuerySerializer],
        responses={200: MonsterPageSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    retrieve=extend_schema(
        summary="Карточка монстра",
        description="Учитель видит только активные шаблоны, администратор также видит неактивные и архивные.",
        responses={200: MonsterSerializer, **DETAIL_ERRORS},
    ),
    create=extend_schema(
        summary="Создать шаблон монстра",
        description=(
            "За победу над любым монстром полагаются монеты. У мимика дополнительно "
            "выбирают оружие drop_item_id. Шанс его выпадения зависит от цены и вычисляется автоматически. "
            + ACTIONS
        ),
        request=MonsterWriteSerializer,
        responses={201: MonsterSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    update=extend_schema(
        summary="Обновить шаблон монстра",
        description=ACTIONS,
        request=MonsterWriteSerializer,
        responses=MONSTER_EDIT_RESPONSES,
    ),
    partial_update=extend_schema(
        summary="Изменить отдельные поля монстра",
        description=ACTIONS + " Без поля attacks прежние действия сохраняются.",
        request=MonsterWriteSerializer,
        responses=MONSTER_EDIT_RESPONSES,
    ),
    image=extend_schema(methods=["PUT"], responses=MONSTER_EDIT_RESPONSES),
)
class MonsterViewSet(TemplateViewSet):
    queryset = MonsterTemplate.objects.select_related("drop_item").prefetch_related("attacks")
    serializer_class = MonsterSerializer
    list_serializer_class = MonsterSerializer
    write_serializer_class = MonsterWriteSerializer
    query_serializer_class = MonsterListQuerySerializer
    filters = ("kind", "intelligence", "is_active", "is_archived")

    def get_permissions(self):
        if self.action in {"list", "retrieve", "image"} and self.request.method in {"GET", "HEAD"}:
            return [IsMazeEditor()]
        return super().get_permissions()

    def get_queryset(self) -> QuerySet[MonsterTemplate]:
        if getattr(self, "swagger_fake_view", False):
            return MonsterTemplate.objects.none()
        rows = super().get_queryset()
        if self.request.user.role.code == Role.Code.TEACHER:
            return rows.filter(is_active=True, is_archived=False)
        return rows

    def list_rows(self, params: dict[str, Any]) -> QuerySet[MonsterTemplate]:
        # Для шанса нужна только численность эффектов у оружия на текущей странице.
        effects = ItemEffect.objects.filter(item_id=OuterRef("drop_item_id")).order_by().values("item_id")
        rows = super().list_rows(params).annotate(
            drop_effect_count=Coalesce(effects.annotate(total=Count("pk")).values("total"), 0),
        )
        ordering = params["ordering"]
        if ordering.removeprefix("-") == "intelligence":
            level = Case(
                When(intelligence=MonsterIntelligence.STATIC, then=0),
                When(intelligence=MonsterIntelligence.MOBILE, then=1),
                When(intelligence=MonsterIntelligence.SMART, then=2),
                default=3,
            )
            return rows.order_by(level.desc() if ordering.startswith("-") else level.asc(), "id")
        return rows

    @transaction.atomic
    def create(self, request: Request) -> Response:
        # Валидация блокирует выбранный предмет до сохранения шаблона.
        return super().create(request)
