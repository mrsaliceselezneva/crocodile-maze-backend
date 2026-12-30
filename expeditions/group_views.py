from typing import Any

from django.db import transaction
from django.db.models import Count, Q, QuerySet
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response

from core.management_api import ACCESS_ERRORS, CONFLICT, DETAIL_ERRORS, INVALID, AdminViewSet, IsMazeEditor
from maze.models import MazeStatus
from users.models import Role
from users.permissions import IsMazeAdmin

from .grants import grant_history
from .group_serializers import (
    GrantHistoryPageSerializer, GrantHistoryQuerySerializer,
    GroupDetailSerializer, GroupGrantSerializer, GroupListQuerySerializer,
    GroupMazesSerializer, GroupPageSerializer, GroupPlayerSerializer, GroupPositionsSerializer, GroupRowSerializer,
    GroupStudentsSerializer, GroupWriteSerializer, InviteStudentSerializer, PositionsQuerySerializer,
)
from .group_services import (
    add_player, add_students, additional_players, assign_mazes, describe_positions, grant_steps,
    lock_player, remove_student, save_group, unassign_maze,
)
from .invitations import invite_student, lock_teacher, pending_invitations
from .models import Assignment, StudyGroup
from .stats import stats_state
from .stats_views import StatsQuerySerializer, StudentStatsReadSerializer, stats_assignment

CHANGED = {200: GroupDetailSerializer, 400: INVALID, **DETAIL_ERRORS}


@extend_schema(tags=["Учебные группы"])
@method_decorator(never_cache, name="dispatch")
@extend_schema_view(
    list=extend_schema(
        summary="Группы и количество учеников и назначений",
        parameters=[GroupListQuerySerializer],
        responses={200: GroupPageSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    retrieve=extend_schema(
        summary="Состав группы, балансы, очередь лабиринтов и прогресс учеников",
        responses={200: GroupDetailSerializer, **DETAIL_ERRORS},
    ),
    create=extend_schema(
        summary="Создать учебную группу",
        request=GroupWriteSerializer,
        responses={201: GroupDetailSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    partial_update=extend_schema(
        summary="Изменить название группы, разрешение на отряды или учителя", request=GroupWriteSerializer, responses=CHANGED,
    ),
    destroy=extend_schema(
        summary="Удалить группу, сохранив карты и результаты прохождений", responses={204: None, **DETAIL_ERRORS},
    ),
)
class GroupViewSet(AdminViewSet):
    permission_classes = [IsMazeEditor]
    queryset = StudyGroup.objects.select_related("teacher", "creator").only(
        "name", "allow_squads", "teacher__username", "teacher__first_name", "teacher__last_name",
        "creator__username", "creator__first_name", "creator__last_name",
    )
    serializer_class = GroupDetailSerializer
    list_serializer_class = GroupRowSerializer
    query_serializer_class = GroupListQuerySerializer
    write_serializer_class = GroupWriteSerializer
    http_method_names = ["get", "post", "patch", "delete", "head", "options"]

    def get_queryset(self) -> QuerySet[StudyGroup]:
        if getattr(self, "swagger_fake_view", False):
            return StudyGroup.objects.none()
        rows = super().get_queryset()
        actor = self.request.user
        if actor.role.code == Role.Code.TEACHER:
            return rows.filter(teacher_id=actor.pk, teacher__is_active=True, teacher__role_id=actor.role_id)
        return rows

    def list_rows(self, params: dict[str, Any]) -> QuerySet[StudyGroup]:
        rows = self.get_queryset()
        if search := params["search"]:
            rows = rows.filter(name__icontains=search)
        members = None
        if self.request.user.role.code == Role.Code.TEACHER:
            members = Q(memberships__student__role__code=Role.Code.STUDENT)
        return rows.annotate(
            student_count=Count("memberships", filter=members, distinct=True),
            maze_count=Count("assignments", filter=Q(assignments__ended_at=None), distinct=True),
        ).order_by("-id")

    @transaction.atomic
    def _save(self, request: Request, pk: int | None = None) -> Response:
        form = GroupWriteSerializer(data=request.data, partial=pk is not None)
        form.is_valid(raise_exception=True)
        changes = dict(form.validated_data)
        if pk is None:
            changes["creator"] = request.user
        if request.user.role.code == Role.Code.TEACHER:
            if "teacher_id" in changes:
                raise PermissionDenied("Назначить учителя может только администратор.")
            if pk is None:
                changes["teacher"] = lock_teacher(request.user.pk, actor=request.user)
        elif "teacher_id" in changes:
            teacher_id = changes.pop("teacher_id")
            changes["teacher"] = lock_teacher(teacher_id) if teacher_id is not None else None
        group = save_group(self.get_object() if pk is not None else None, **changes)
        return Response(self.get_serializer(group).data, status=200 if pk is not None else 201)

    def create(self, request: Request) -> Response:
        return self._save(request)

    def partial_update(self, request: Request, pk: int) -> Response:
        return self._save(request, pk)

    @transaction.atomic
    def destroy(self, request: Request, pk: int) -> Response:
        group = self.get_object()
        unassign_maze(group)
        group.delete()
        return Response(status=204)

    @extend_schema(
        summary="Добавить активных учеников в группу",
        request=GroupStudentsSerializer, responses=CHANGED,
    )
    @action(detail=True, methods=["post"], permission_classes=[IsMazeAdmin])
    @transaction.atomic
    def students(self, request: Request, pk: int) -> Response:
        form = GroupStudentsSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        group = self.get_object()
        add_students(group, **form.validated_data)
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Добавить учителя или администратора для игры по хендлу",
        description="Добавление игрока не даёт прав управления группой.",
        request=GroupPlayerSerializer, responses={**CHANGED, 409: CONFLICT},
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def players(self, request: Request, pk: int) -> Response:
        form = GroupPlayerSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        player = lock_player(**form.validated_data)
        group = self.get_object()
        add_player(group, player)
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Убрать дополнительного игрока из группы",
        responses={200: GroupDetailSerializer, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["delete"], url_path="players/<int:user_id>")
    @transaction.atomic
    def remove_player(self, request: Request, pk: int, user_id: int) -> Response:
        group = self.get_object()
        player = get_object_or_404(additional_players(group), pk=user_id)
        group.players.remove(player)
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Пригласить ученика по хендлу от имени учителя",
        request=InviteStudentSerializer, responses={**CHANGED, 409: CONFLICT},
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def invitations(self, request: Request, pk: int) -> Response:
        if request.user.role.code != Role.Code.TEACHER:
            raise PermissionDenied("Приглашения отправляет учитель группы.")
        form = InviteStudentSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        lock_teacher(request.user.pk, actor=request.user)
        group = self.get_object()
        invite_student(group, **form.validated_data)
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Отозвать приглашение в группу", responses={200: GroupDetailSerializer, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["delete"], url_path="invitations/<int:invitation_id>")
    @transaction.atomic
    def cancel_invitation(self, request: Request, pk: int, invitation_id: int) -> Response:
        group = self.get_object()
        get_object_or_404(pending_invitations(), pk=invitation_id, group=group).delete()
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Исключить ученика, сохранив его прогресс",
        responses={200: GroupDetailSerializer, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["delete"], url_path="students/<int:student_id>")
    @transaction.atomic
    def remove_student(self, request: Request, pk: int, student_id: int) -> Response:
        group = self.get_object()
        remove_student(group, student_id, students_only=request.user.role.code == Role.Code.TEACHER)
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Назначить лабиринты в порядке выбора",
        description=(
            "Подходят READY и IN_USE. Учитель назначает собственные карты. "
            "Повторный выбор уже назначенной карты не меняет очередь."
        ),
        request=GroupMazesSerializer, responses=CHANGED,
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def mazes(self, request: Request, pk: int) -> Response:
        form = GroupMazesSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        group = self.get_object()
        teacher_id = request.user.pk if request.user.role.code == Role.Code.TEACHER else None
        assign_mazes(group, **form.validated_data, teacher_id=teacher_id)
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
    def positions(self, request: Request, pk: int, maze_id: int) -> Response:
        if len(request.query_params.getlist("assignment_id")) > 1:
            raise ValidationError({"assignment_id": ["Укажите назначение один раз."]})
        if len(request.query_params.getlist("student_id")) > 1:
            raise ValidationError({"student_id": ["Укажите ученика один раз."]})
        query = PositionsQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        student_id = query.validated_data.get("student_id")
        assignments = Assignment.objects.select_related("group", "maze").only(
            "group__name", "maze__placements", "won_at", "extra_day", "patrols", "slain", "slain_on",
        )
        assignment = get_object_or_404(
            assignments, group__in=self.get_queryset(),
            pk=query.validated_data["assignment_id"], group_id=pk, maze_id=maze_id,
            ended_at__isnull=True, maze__status=MazeStatus.IN_USE,
        )
        self.check_object_permissions(request, assignment.group)
        positions = describe_positions(
            assignment, student_id=student_id, students_only=request.user.role.code == Role.Code.TEACHER,
        )
        return Response(GroupPositionsSerializer(positions).data)

    @extend_schema(
        summary="Выдать или списать шаги, золото или баллы развития",
        description=(
            "Администратор может изменить баланс ученика любой группы, учитель — только назначенной ему группы. "
            "По умолчанию меняются шаги. При нехватке ресурса сервер вернёт 409. "
            "Повтор с тем же request_id и параметрами безопасен."
        ),
        request=GroupGrantSerializer, responses={**CHANGED, 409: CONFLICT},
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def steps(self, request: Request, pk: int) -> Response:
        form = GroupGrantSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        group = grant_steps(pk, request.user, **form.validated_data)
        return Response(self.get_serializer(group).data)

    @extend_schema(
        summary="Характеристики ученика группы",
        description="Текущее здоровье и мана относятся к активному прохождению в этой группе. "
                    "Если на выбранной карте его нет, доступны только максимумы.",
        parameters=[StatsQuerySerializer],
        responses={200: StudentStatsReadSerializer, 400: INVALID, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["get"], url_path="students/<int:student_id>/stats")
    def student_stats(self, request: Request, pk: int, student_id: int) -> Response:
        group = get_object_or_404(
            self.get_queryset(), pk=pk, memberships__student_id=student_id,
            memberships__student__role__code=Role.Code.STUDENT,
        )
        self.check_object_permissions(request, group)
        assignment_id = stats_assignment(request)
        if assignment_id is not None:
            get_object_or_404(group.assignments.only("pk"), pk=assignment_id, ended_at=None)
        state = stats_state(student_id, assignment_id, group_id=group.pk)
        return Response(StudentStatsReadSerializer(state).data)

    @extend_schema(
        summary="Журнал начислений и списаний ученика во всех группах",
        description="Только для администратора. Ученик должен состоять в группе из адреса запроса. "
                    "Для всего журнала передайте source=ALL. Без фильтра источника видны только ручные операции.",
        parameters=[GrantHistoryQuerySerializer],
        responses={200: GrantHistoryPageSerializer, 400: INVALID, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["get"], url_path="students/<int:student_id>/grants", permission_classes=[IsMazeAdmin])
    def grants(self, request: Request, pk: int, student_id: int) -> Response:
        if any(len(values) > 1 for _, values in request.query_params.lists()):
            raise ValidationError({"detail": "Укажите каждый параметр только один раз."})
        query = GrantHistoryQuerySerializer(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        params = query.validated_data
        group = self.get_object()
        get_object_or_404(group.memberships.only("pk", "group_id"), student_id=student_id)
        return Response(GrantHistoryPageSerializer(grant_history(student_id, **params)).data)
