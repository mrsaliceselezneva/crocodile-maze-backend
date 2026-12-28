from random import Random
from typing import Any

from django.db import transaction
from django.db.models import Exists, OuterRef, Q, QuerySet
from django.utils import timezone
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from core.management_api import (
    ACCESS_ERRORS, CONFLICT, DETAIL_ERRORS, INVALID, AdminViewSet, IsMazeEditor, StateConflict, order_rows,
)
from expeditions.models import Assignment
from users.models import Role

from .generator import NoMonsterSpace, NoObjectSpace, generate, place_objects
from .models import Maze, MazeStatus
from .serializers import (
    MazeAdditionsSerializer, MazeCreateSerializer, MazeDeleteQuerySerializer, MazeDetailSerializer,
    MazeGenerateSerializer, MazeLayoutSerializer, MazeListQuerySerializer, MazePageSerializer,
    MazePopulateSerializer, MazeRenameSerializer, MazeRevisionSerializer, MazeRowSerializer, MazeUpdateSerializer,
)
from .services import check_layout, check_revision, copy_maze, with_monsters


@extend_schema(tags=["Лабиринты"])
@extend_schema_view(
    list=extend_schema(
        summary="Карты без сеток, с фильтром по статусам",
        description=(
            "Администратор видит все карты. Учитель видит свои карты и карты, назначенные его группам. "
            "Изменять, копировать и удалять учитель может только собственные карты."
        ),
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
            "ID и размеры карты сохраняются. Для переименования карты в игре используйте rename."
        ),
        request=MazeUpdateSerializer,
        responses={200: MazeDetailSerializer, 400: INVALID, 409: CONFLICT, **DETAIL_ERRORS},
    ),
)
class MazeViewSet(AdminViewSet):
    permission_classes = [IsMazeEditor]
    queryset = Maze.objects.all()
    serializer_class = MazeDetailSerializer
    list_serializer_class = MazeRowSerializer
    query_serializer_class = MazeListQuerySerializer
    create_serializer_class = MazeCreateSerializer
    write_serializer_class = MazeUpdateSerializer
    http_method_names = ["get", "post", "put", "delete", "head", "options"]

    def get_queryset(self) -> QuerySet[Maze]:
        if getattr(self, "swagger_fake_view", False):
            return Maze.objects.none()
        reading = self.request.method in {"GET", "HEAD"}
        rows = with_monsters() if reading else super().get_queryset()
        user = self.request.user
        if user.role.code == Role.Code.ADMIN:
            return rows
        if not reading:
            # Включая копирование. Назначение чужой карты даёт право только на чтение.
            return rows.filter(owner_id=user.pk)
        assigned = Assignment.objects.filter(
            maze_id=OuterRef("pk"), group__teacher_id=user.pk, ended_at__isnull=True,
        )
        return rows.filter(Q(owner_id=user.pk) | Exists(assigned))

    def list_rows(self, params: dict[str, Any]) -> QuerySet[Maze]:
        rows = self.get_queryset().defer("walls", "placements", "doors")
        if params["mine"]:
            rows = rows.filter(owner_id=self.request.user.pk)
        if statuses := params.get("status"):
            rows = rows.filter(status__in=statuses)
        if term := params["search"]:
            code = term.upper().removeprefix("MZ-").lstrip("0")
            matches = Q(name__icontains=term)
            if code.isascii() and code.isdecimal():
                matches |= Q(pk=int(code)) if term.upper().startswith("MZ-") else Q(pk__contains=code)
            rows = rows.filter(matches)
        return order_rows(rows, params["ordering"])

    def get_editable_object(self) -> Maze:
        maze: Maze = self.get_object()
        if maze.status == MazeStatus.IN_USE:
            raise StateConflict("Лабиринт уже в игре. Можно изменить название или создать копию.")
        return maze

    @extend_schema(
        summary="Переименовать лабиринт в любом статусе без изменения схемы и прохождений",
        request=MazeRenameSerializer,
        responses={200: MazeDetailSerializer, 400: INVALID, 409: CONFLICT, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def rename(self, request: Request, pk: int) -> Response:
        form = MazeRenameSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        maze = self.get_object()
        check_revision(maze, form.validated_data["revision"])
        name = form.validated_data["name"]
        if maze.name != name:
            maze.name = name
            maze.revision += 1
            maze.save(update_fields=["name", "revision"])
        return Response(self.get_serializer(with_monsters().get(pk=maze.pk)).data)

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
        draft = copy_maze(source, owner_id=request.user.pk, name=form.validated_data.get("name"))
        return Response(MazeRowSerializer(draft, context=self.get_serializer_context()).data, status=201)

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
        maze.assignments.filter(private_owner__isnull=False, ended_at=None).update(ended_at=timezone.now())
        maze.delete()
        return Response(status=204)

    @extend_schema(
        summary="Расставить дополнительные объекты на текущей сетке без сохранения",
        description=(
            "Передайте стены, уже занятые клетки, позиции ключей и количество новых объектов. "
            "Нужен путь от старта до финиша. В ответе только новые объекты для редактора."
        ),
        request=MazePopulateSerializer,
        responses={200: MazeAdditionsSerializer, 400: INVALID, **ACCESS_ERRORS},
    )
    @action(detail=False, methods=["post"])
    def populate(self, request: Request) -> Response:
        form = MazePopulateSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        params = form.validated_data.copy()
        params.pop("height")
        try:
            added = place_objects(rng=Random(params.pop("seed", None)), **params)
        except NoMonsterSpace as exc:
            raise ValidationError({"monsters": [str(exc)]}) from exc
        except NoObjectSpace as exc:
            raise ValidationError({"objects": [str(exc)]}) from exc
        return Response({"objects": added})

    @extend_schema(
        summary="Получить заготовку без сохранения",
        description=(
            "min_path от 1 до width × height − 1. Старт и финиш занимают две клетки. "
            "Укажите каждый шаблон один раз. В monsters передавайте обычных монстров, "
            "в mimics — мимиков для сундуков. Сильным монстрам нужны клетки ближе к финишу. "
            "Одинаковый seed при тех же параметрах монстров воспроизводит результат."
        ),
        request=MazeGenerateSerializer,
        responses={200: MazeLayoutSerializer, 400: INVALID, **ACCESS_ERRORS},
    )
    @action(detail=False, methods=["post"], url_path="generate")
    def generate_layout(self, request: Request) -> Response:
        form = MazeGenerateSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        try:
            layout = generate(**form.validated_data)
        except NoMonsterSpace as exc:
            raise ValidationError({"monsters": [str(exc)]}) from exc
        except NoObjectSpace as exc:
            raise ValidationError({"objects": [str(exc)]}) from exc
        distance = check_layout(**layout, ready=True)
        if distance is None or distance < form.validated_data["min_path"]:
            raise ValidationError({"min_path": ["Не удалось построить путь заданной длины."]})
        return Response(layout)
