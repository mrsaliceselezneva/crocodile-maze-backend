from typing import Any

from django.db import transaction
from django.db.models import Q, QuerySet
from django.db.models.deletion import ProtectedError
from django.shortcuts import get_object_or_404
from django.utils.decorators import method_decorator
from django.views.decorators.cache import never_cache
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.decorators import action
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.settings import api_settings
from rest_framework_simplejwt.token_blacklist.models import OutstandingToken

from core.management_api import (
    ACCESS_ERRORS,
    CONFLICT,
    DETAIL_ERRORS,
    INVALID,
    AdminViewSet,
    StateConflict,
    order_rows,
)
from expeditions.models import Assignment, Membership
from expeditions.squads import remove_member
from expeditions.stats import stats_state
from expeditions.stats_views import StudentStatsReadSerializer

from .management_serializers import (
    AdmissionSerializer,
    AdminUserCreateSerializer,
    DeleteUserSerializer,
    ProfileEditSerializer,
    SetPasswordSerializer,
    UserDetailSerializer,
    UserListQuerySerializer,
    UserPageSerializer,
    UserRowSerializer,
)
from .models import Role, User
from .registration import decide_registration, search_users
from .services import change_account_activity, change_user_role, reset_user_password

EDIT_RESPONSES = {200: UserDetailSerializer, 400: INVALID, **DETAIL_ERRORS}
ROLE_RESPONSES = {204: None, 409: CONFLICT, **DETAIL_ERRORS}


@extend_schema(tags=["Управление пользователями"])
@extend_schema_view(
    list=extend_schema(
        summary="Все пользователи, включая заблокированных",
        parameters=[UserListQuerySerializer],
        responses={200: UserPageSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    retrieve=extend_schema(
        summary="Карточка пользователя", responses={200: UserDetailSerializer, **DETAIL_ERRORS}
    ),
    create=extend_schema(
        summary="Создать ученика или учителя без заявки",
        description=(
            "Роль STUDENT (по умолчанию) или TEACHER назначается при создании. "
            "Аккаунт активен, статус заявки — null. Аватар назначает сервер."
        ),
        request=AdminUserCreateSerializer,
        responses={201: UserDetailSerializer, 400: INVALID, **ACCESS_ERRORS},
    ),
    update=extend_schema(
        summary="Заменить имя, фамилию и хендл",
        request=ProfileEditSerializer,
        responses=EDIT_RESPONSES,
    ),
    partial_update=extend_schema(
        summary="Изменить имя, фамилию или хендл",
        request=ProfileEditSerializer,
        responses=EDIT_RESPONSES,
    ),
)
class UserManagementViewSet(AdminViewSet):
    queryset = User.objects.select_related("role", "avatar")
    serializer_class = UserDetailSerializer
    list_serializer_class = UserRowSerializer
    query_serializer_class = UserListQuerySerializer
    create_serializer_class = AdminUserCreateSerializer
    write_serializer_class = ProfileEditSerializer

    def list_rows(self, params: dict[str, Any]) -> QuerySet[User]:
        rows = self.get_queryset()
        if "role" in params:
            rows = rows.filter(role__code=params["role"])
        if "is_active" in params:
            rows = rows.filter(is_active=params["is_active"])
        rows = search_users(rows, params["search"].removeprefix("@").strip())
        ordering = params["ordering"].replace("role", "role__code")
        return order_rows(rows, ordering)

    @extend_schema(
        summary="Характеристики ученика, в том числе без группы",
        responses={200: StudentStatsReadSerializer, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["get"])
    @method_decorator(never_cache)
    def stats(self, request: Request, pk: int) -> Response:
        student = get_object_or_404(User.objects.only("pk"), pk=pk, role__code=Role.Code.STUDENT)
        return Response(StudentStatsReadSerializer(stats_state(student.pk)).data)

    def other_account(self) -> User:
        user: User = self.get_object()
        if user.pk == self.request.user.pk:
            raise PermissionDenied("Нельзя менять собственную роль или блокировать свой аккаунт.")
        return user

    @extend_schema(
        summary="Удалить пользователя без возможности восстановления",
        description=(
            "Передайте точный хендл, роль и статус заявки из подтверждаемой строки. "
            "Группы и лабиринты сохранятся, прохождения и рюкзак пользователя будут удалены. "
            "Свою, административную или служебную учётную запись удалить нельзя."
        ),
        request=DeleteUserSerializer,
        responses={400: INVALID, **ROLE_RESPONSES},
    )
    @action(detail=True, methods=["post"], url_path="delete")
    @transaction.atomic
    def delete_account(self, request: Request, pk: int) -> Response:
        # Как при совместном ходе, блокируем назначения и участие до строки User.
        list(Assignment.objects.select_for_update(of=("self",)).filter(
            Q(group__memberships__student_id=pk) | Q(private_owner_id=pk), ended_at=None,
        ).order_by("pk").values_list("pk", flat=True))
        list(Membership.objects.select_for_update().filter(student_id=pk).order_by("pk").values_list("pk", flat=True))
        user = self.get_object()
        if user.pk == request.user.pk or user.role.code == Role.Code.ADMIN or user.is_staff or user.is_superuser:
            raise PermissionDenied("Нельзя удалить свой аккаунт, администратора или служебную учётную запись.")
        data = DeleteUserSerializer(data=request.data)
        data.is_valid(raise_exception=True)
        if data.validated_data != {
            "username": user.username,
            "role": user.role.code,
            "registration_status": user.registration_status,
        }:
            raise StateConflict("Хендл, роль или статус заявки изменились. Обновите список пользователей.")
        try:
            # До каскадного удаления прохождений отменяем голоса и передаём ход в бою.
            remove_member(None, user.pk)
            # Simple JWT по умолчанию оставляет записи токенов без владельца.
            OutstandingToken.objects.filter(user=user).delete()
            user.delete()
        except ProtectedError as exc:
            raise StateConflict("У аккаунта остались защищённые связи. Удаление отменено.") from exc
        return Response(status=204)

    @extend_schema(
        summary="Принять гостя с открытой заявкой PENDING",
        description="Назначает STUDENT (по умолчанию) или TEACHER и очищает статус заявки.",
        request=AdmissionSerializer,
        responses={400: INVALID, **ROLE_RESPONSES},
    )
    @action(detail=True, methods=["post"], parser_classes=api_settings.DEFAULT_PARSER_CLASSES)
    @transaction.atomic
    def approve(self, request: Request, pk: int) -> Response:
        user = self.other_account()
        role = AdmissionSerializer.parse_role(request.data)
        if not decide_registration(user.pk, action="approve", role=role):
            raise StateConflict("Нет открытой заявки для подтверждения.")
        return Response(status=204)

    @transaction.atomic
    def _change_role(self, target: Role.Code) -> Response:
        user = self.other_account()
        if not change_user_role(user, target=target):
            raise StateConflict(f"Переход из роли {user.role.code} в {target.value} недоступен.")
        return Response(status=204)

    @extend_schema(
        summary="Назначить гостя или ученика учителем",
        description=(
            "GUEST с заявкой PENDING или REJECTED, а также STUDENT становится TEACHER. "
            "Статус заявки очищается. Роль учителя не даёт прав администратора."
        ),
        request=None,
        responses=ROLE_RESPONSES,
    )
    @action(detail=True, methods=["post"], url_path="make-teacher")
    def make_teacher(self, request: Request, pk: int) -> Response:
        return self._change_role(Role.Code.TEACHER)

    @extend_schema(
        summary="Перевести учителя в ученики",
        description="Только TEACHER → STUDENT. Для гостя используйте подтверждение заявки.",
        request=None,
        responses=ROLE_RESPONSES,
    )
    @action(detail=True, methods=["post"], url_path="make-student")
    def make_student(self, request: Request, pk: int) -> Response:
        return self._change_role(Role.Code.STUDENT)

    @extend_schema(
        summary="Вернуть ученика или учителя в гости с заявкой PENDING",
        request=None,
        responses=ROLE_RESPONSES,
    )
    @action(detail=True, methods=["post"], url_path="return-to-guest")
    def return_to_guest(self, request: Request, pk: int) -> Response:
        return self._change_role(Role.Code.GUEST)

    @extend_schema(
        summary="Заблокировать аккаунт и отозвать токены",
        request=None,
        responses={204: None, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def block(self, request: Request, pk: int) -> Response:
        change_account_activity(self.other_account(), active=False)
        return Response(status=204)

    @extend_schema(
        summary="Разблокировать аккаунт", request=None, responses={204: None, **DETAIL_ERRORS}
    )
    @action(detail=True, methods=["post"])
    @transaction.atomic
    def unblock(self, request: Request, pk: int) -> Response:
        change_account_activity(self.get_object(), active=True)
        return Response(status=204)

    @extend_schema(
        summary="Установить новый пароль и отозвать токены",
        request=SetPasswordSerializer,
        responses={204: None, 400: INVALID, **DETAIL_ERRORS},
    )
    @action(detail=True, methods=["post"], url_path="set-password")
    @transaction.atomic
    def set_password(self, request: Request, pk: int) -> Response:
        user = self.get_object()
        serializer = SetPasswordSerializer(data=request.data, context={"user": user})
        serializer.is_valid(raise_exception=True)
        reset_user_password(user, serializer.validated_data["password"])
        return Response(status=204)
