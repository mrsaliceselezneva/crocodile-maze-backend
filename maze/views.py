from typing import Any

from django.db import transaction
from django.db.models import QuerySet
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from core.management_api import (
    ACCESS_ERRORS, CONFLICT, DETAIL_ERRORS, INVALID, AdminViewSet, StateConflict, order_rows,
)

from .generator import generate
from .models import Maze, MazeStatus
from .serializers import (
    MazeCreateSerializer, MazeDeleteQuerySerializer, MazeDetailSerializer, MazeGenerateSerializer,
    MazeLayoutSerializer, MazeListQuerySerializer, MazePageSerializer, MazeRevisionSerializer,
    MazeRowSerializer, MazeUpdateSerializer,
)
from .services import check_layout, check_revision, copy_maze, with_monsters


@extend_schema(tags=["Лабиринты"])
@extend_schema_view(
    list=extend_schema(
        summary="Карты без сеток, с фильтром по статусам",
        parameters=[MazeListQuerySerializer],
        responses={200: MazePageSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    retrieve=extend_schema(
        summary="Карта со стенами, объектами и параметрами создания",
        responses={200: MazeDetailSerializer, **DETAIL_ERRORS},
    ),
    create=extend_schema(
        summary="Сохранить новый лабиринт",
        description=(
            "DRAFT допускает незавершённое поле. Для READY нужны один старт, один финиш "
            "и путь между ними. Нумерация клеток от нуля, слева направо, снизу вверх. "
            "Одна клетка вмещает один объект. Для CHEST нужен ID активного мимика, "
            "для MONSTER — обычного монстра. Размеры карты после записи неизменны."
        ),
        request=MazeCreateSerializer,
        responses={201: MazeDetailSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    update=extend_schema(
        summary="Изменить черновик или готовый лабиринт",
        description=(
            "Передайте актуальную revision и новый статус DRAFT или READY. "
            "Для READY обязательны старт, финиш и путь между ними. "
            "ID и размеры карты сохраняются. Используемые карты (IN_USE) менять нельзя."
        ),
        request=MazeUpdateSerializer,
        responses={200: MazeDetailSerializer, 400: INVALID, 409: CONFLICT, **DETAIL_ERRORS},
    ),
)
class MazeViewSet(AdminViewSet):
    queryset = Maze.objects.all()
    serializer_class = MazeDetailSerializer
    list_serializer_class = MazeRowSerializer
    query_serializer_class = MazeListQuerySerializer
    create_serializer_class = MazeCreateSerializer
    write_serializer_class = MazeUpdateSerializer
    http_method_names = ["get", "post", "put", "delete", "head", "options"]

    def get_queryset(self) -> QuerySet[Maze]:
        if self.request.method in {"GET", "HEAD"}:
            return with_monsters()
        return super().get_queryset()

    def list_rows(self, params: dict[str, Any]) -> QuerySet[Maze]:
        rows = self.get_queryset().defer("walls", "placements")
        if statuses := params.get("status"):
            rows = rows.filter(status__in=statuses)
        if term := params["search"]:
            code = term.upper().removeprefix("MZ-").lstrip("0")
            if not code.isascii() or not code.isdecimal():
                return rows.none()
            if term.upper().startswith("MZ-"):
                rows = rows.filter(pk=int(code))
            else:
                rows = rows.filter(pk__contains=code)
        return order_rows(rows, params["ordering"])

    def get_editable_object(self) -> Maze:
        maze: Maze = self.get_object()
        if maze.status == MazeStatus.IN_USE:
            raise StateConflict("Используемый лабиринт нельзя изменить или удалить. Можно создать копию.")
        return maze

    @extend_schema(
        summary="Скопировать лабиринт в новый черновик",
        description=(
            "Копирует DRAFT, READY или IN_USE при совпадении revision. "
            "Новый черновик с revision 1 сохраняет схему и ссылки на монстров, "
            "включая архивные. Назначение группе не переносится. Исходная карта не меняется."
        ),
        request=MazeRevisionSerializer,
        responses={201: MazeRowSerializer, 400: INVALID, 409: CONFLICT, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def copy(self, request: Request, pk: int) -> Response:
        form = MazeRevisionSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        # Копирование блокирует исходную строку для сверки версии, но не изменяет её.
        source = self.get_object()
        check_revision(source, form.validated_data["revision"])
        return Response(MazeRowSerializer(copy_maze(source)).data, status=201)

    @extend_schema(
        summary="Удалить неиспользуемый лабиринт",
        parameters=[MazeDeleteQuerySerializer],
        responses={204: None, 400: INVALID, 409: CONFLICT, **DETAIL_ERRORS},
    )
    @transaction.atomic
    def destroy(self, request: Request, pk: int) -> Response:
        query = MazeDeleteQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        maze = self.get_editable_object()
        if "revision" in query.validated_data:
            check_revision(maze, query.validated_data["revision"])
        maze.delete()
        return Response(status=204)

    @extend_schema(
        summary="Получить заготовку без сохранения",
        description=(
            "min_path от 1 до width × height − 1. Старт и финиш занимают две клетки. "
            "Укажите каждый шаблон один раз. В monsters передавайте обычных монстров, "
            "в mimics — мимиков для сундуков. Одинаковый seed воспроизводит результат."
        ),
        request=MazeGenerateSerializer,
        responses={200: MazeLayoutSerializer, 400: INVALID, **ACCESS_ERRORS},
    )
    @action(detail=False, methods=["post"], url_path="generate")
    def generate_layout(self, request: Request) -> Response:
        form = MazeGenerateSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        layout = generate(**form.validated_data)
        distance = check_layout(**layout, ready=True)
        if distance is None or distance < form.validated_data["min_path"]:
            raise ValidationError({"min_path": ["Не удалось построить путь заданной длины."]})
        return Response(layout)
