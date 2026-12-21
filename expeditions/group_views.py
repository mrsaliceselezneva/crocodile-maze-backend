from typing import Any

from django.db import transaction
from django.db.models import Count, Q, QuerySet
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from core.management_api import ACCESS_ERRORS, CONFLICT, DETAIL_ERRORS, INVALID, AdminViewSet
from maze.models import MazeStatus

from .group_serializers import (
    GroupDetailSerializer, GroupGrantSerializer, GroupListQuerySerializer,
    GroupMazesSerializer, GroupPageSerializer, GroupPositionsSerializer, GroupRowSerializer,
    GroupStudentsSerializer, GroupWriteSerializer, PositionsQuerySerializer,
)
from .group_services import (
    add_students, assign_mazes, describe_positions, grant_steps, remove_student, unassign_maze,
)
from .models import Assignment, StudyGroup

CHANGED = {200: GroupDetailSerializer, 400: INVALID, **DETAIL_ERRORS}


@extend_schema(tags=["Учебные группы"])
@extend_schema_view(
    list=extend_schema(
        summary="Группы и количество учеников и назначений",
        parameters=[GroupListQuerySerializer],
        responses={200: GroupPageSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    retrieve=extend_schema(
        summary="Состав группы, шаги, очередь лабиринтов и прогресс учеников",
        responses={200: GroupDetailSerializer, **DETAIL_ERRORS},
    ),
    create=extend_schema(
        summary="Создать учебную группу",
        request=GroupWriteSerializer,
        responses={201: GroupDetailSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    partial_update=extend_schema(
        summary="Переименовать группу", request=GroupWriteSerializer, responses=CHANGED,
    ),
)
class GroupViewSet(AdminViewSet):
    queryset = StudyGroup.objects.all()
    serializer_class = GroupDetailSerializer
    list_serializer_class = GroupRowSerializer
    query_serializer_class = GroupListQuerySerializer
    write_serializer_class = GroupWriteSerializer
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def list_rows(self, params: dict[str, Any]) -> QuerySet[StudyGroup]:
        rows = self.get_queryset()
        if search := params["search"]:
            rows = rows.filter(name__icontains=search)
        return rows.annotate(
            student_count=Count("memberships", distinct=True),
            maze_count=Count("assignments", filter=Q(assignments__ended_at=None), distinct=True),
        ).order_by("-id")

    @extend_schema(
        summary="Добавить активных учеников в группу",
        request=GroupStudentsSerializer, responses=CHANGED,
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def students(self, request: Request, pk: int) -> Response:
        form = GroupStudentsSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        group = self.get_object()
        add_students(group, **form.validated_data)
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Исключить ученика, сохранив его прогресс",
        responses={200: GroupDetailSerializer, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["delete"], url_path="students/<int:student_id>")
    @transaction.atomic
    def remove_student(self, request: Request, pk: int, student_id: int) -> Response:
        group = self.get_object()
        remove_student(group, student_id)
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Назначить лабиринты в порядке выбора",
        description="Подходят READY и IN_USE. Повторный выбор не меняет очередь.",
        request=GroupMazesSerializer, responses=CHANGED,
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def mazes(self, request: Request, pk: int) -> Response:
        form = GroupMazesSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        group = self.get_object()
        assign_mazes(group, **form.validated_data)
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Снять лабиринт с группы, сохранив историю",
        responses={200: GroupDetailSerializer, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["delete"], url_path="mazes/<int:maze_id>")
    @transaction.atomic
    def remove_maze(self, request: Request, pk: int, maze_id: int) -> Response:
        group = self.get_object()
        unassign_maze(group, maze_id)
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Позиции учеников группы на назначенной карте",
        parameters=[PositionsQuerySerializer],
        responses={200: GroupPositionsSerializer, 400: INVALID, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["get"], url_path="mazes/<int:maze_id>/positions")
    @method_decorator(never_cache)
    def positions(self, request: Request, pk: int, maze_id: int) -> Response:
        if len(request.query_params.getlist("assignment_id")) > 1:
            raise ValidationError({"assignment_id": ["Укажите назначение один раз."]})
        if len(request.query_params.getlist("student_id")) > 1:
            raise ValidationError({"student_id": ["Укажите ученика один раз."]})
        query = PositionsQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        student_id = query.validated_data.get("student_id")
        assignments = Assignment.objects.select_related("group").only("group__name", "maze_id", "won_at")
        if student_id is not None:
            assignments = assignments.select_related("maze").only("group__name", "maze__placements", "won_at")
        assignment = get_object_or_404(
            assignments,
            pk=query.validated_data["assignment_id"], group_id=pk, maze_id=maze_id,
            ended_at__isnull=True, maze__status=MazeStatus.IN_USE,
        )
        self.check_object_permissions(request, assignment.group)
        return Response(GroupPositionsSerializer(describe_positions(assignment, student_id=student_id)).data)

    @extend_schema(
        summary="Начислить участнику группы шаги на личный баланс",
        description="Повтор с тем же request_id и параметрами не добавляет шаги ещё раз.",
        request=GroupGrantSerializer, responses={**CHANGED, 409: CONFLICT},
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def steps(self, request: Request, pk: int) -> Response:
        form = GroupGrantSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        group = self.get_object()
        grant_steps(group, request.user, **form.validated_data)
        return Response(self.get_serializer(group).data)
