from collections.abc import Mapping
from typing import Any

from django.db import transaction
from django.db.models import QuerySet
from django.db.models.functions import Collate, Lower
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiResponse, extend_schema_serializer
from rest_framework import serializers, viewsets
from rest_framework.exceptions import APIException
from rest_framework.parsers import JSONParser
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response

from users.authentication import SessionJWTAuthentication
from users.models import Role
from users.permissions import IsMazeAdmin
from users.serializers import DetailErrorSerializer, PositivePageField

ACCESS_ERRORS = {
    401: OpenApiResponse(DetailErrorSerializer, description="Требуется действующий Bearer-токен."),
    403: OpenApiResponse(
        DetailErrorSerializer,
        description="Недостаточно прав для этого действия.",
    ),
}
DETAIL_ERRORS = {
    **ACCESS_ERRORS,
    404: OpenApiResponse(DetailErrorSerializer, description="Объект не найден."),
}
INVALID = OpenApiResponse(
    OpenApiTypes.OBJECT, description="Ошибки полей запроса или параметров списка."
)
CONFLICT = OpenApiResponse(
    DetailErrorSerializer, description="Текущее состояние не допускает операцию."
)


class StateConflict(APIException):
    status_code = 409


class IsMazeEditor(BasePermission):
    message = "Доступ разрешён только учителю или администратору."

    def has_permission(self, request: Request, view: Any) -> bool:
        user = request.user
        return user.is_authenticated and user.role.code in (Role.Code.ADMIN, Role.Code.TEACHER)


class StrictSerializer(serializers.Serializer):
    # Не игнорируем попытки изменить поля, отсутствующие в контракте записи.
    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if isinstance(data, Mapping):
            errors = {
                name: ["Поле недоступно для записи."]
                for name in data
                if name not in self.fields or self.fields[name].read_only
            }
            if self.partial and not data:
                errors["non_field_errors"] = ["Передайте хотя бы одно поле."]
            if errors:
                raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class StrictModelSerializer(serializers.ModelSerializer, StrictSerializer):
    pass


def ordering_field(*fields: str) -> serializers.ChoiceField:
    return serializers.ChoiceField(
        choices=[prefix + name for name in fields for prefix in ("", "-")],
        default="id",
        help_text="Одно поле. Префикс - задаёт убывание. При равенстве сортируем по id.",
    )


def order_rows(rows: QuerySet, ordering: str) -> QuerySet:
    field = ordering.removeprefix("-")
    if field in {"name", "first_name", "last_name"}:
        # При локали en_US порядок кириллицы зависит от системной библиотеки.
        key = Collate(Lower(field), "C")
        return rows.order_by(key.desc() if ordering.startswith("-") else key.asc(), "id")
    return rows.order_by(ordering, "id")


class ListQuerySerializer(StrictSerializer):
    search = serializers.CharField(default="", allow_blank=True, max_length=300)
    is_active = serializers.BooleanField(required=False)
    page = PositivePageField(min_value=1, default=1)
    page_size = PositivePageField(min_value=1, max_value=100, default=10)


@extend_schema_serializer(many=False)
class AdminPageSerializer(serializers.Serializer):
    count = serializers.IntegerField(
        min_value=0, help_text="Число совпадений до разбивки на страницы."
    )


class AdminViewSet(viewsets.GenericViewSet):
    authentication_classes = [SessionJWTAuthentication]
    permission_classes = [IsMazeAdmin]
    parser_classes = [JSONParser]
    pagination_class = None
    lookup_value_converter = "int"
    query_serializer_class: type[ListQuerySerializer]
    list_serializer_class: type[serializers.Serializer]
    write_serializer_class: type[serializers.Serializer]
    create_serializer_class: type[serializers.Serializer] | None = None

    def list_rows(self, params: dict[str, Any]) -> QuerySet:
        raise NotImplementedError

    def list(self, request: Request) -> Response:
        query = self.query_serializer_class(data=request.query_params.dict())
        query.is_valid(raise_exception=True)
        params = query.validated_data
        rows = self.list_rows(params)
        count = rows.count()
        size = params["page_size"]
        start = (params["page"] - 1) * size
        page = rows[start : start + size] if start < count else []
        results = self.list_serializer_class(page, many=True, context=self.get_serializer_context())
        return Response({"count": count, "results": results.data})

    def retrieve(self, request: Request, pk: int) -> Response:
        return Response(self.get_serializer(self.get_object()).data)

    def create(self, request: Request) -> Response:
        serializer = (self.create_serializer_class or self.write_serializer_class)(
            data=request.data, context=self.get_serializer_context(),
        )
        serializer.is_valid(raise_exception=True)
        return Response(self.get_serializer(serializer.save()).data, status=201)

    def get_queryset(self) -> QuerySet:
        rows = super().get_queryset()
        # Все изменения существующего объекта выполняются внутри atomic.
        if self.request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            return rows.select_for_update(of=("self",))
        return rows

    def get_editable_object(self) -> Any:
        return self.get_object()

    @transaction.atomic
    def update(self, request: Request, pk: int, *, partial: bool = False) -> Response:
        serializer = self.write_serializer_class(
            self.get_editable_object(),
            data=request.data,
            partial=partial,
        )
        serializer.is_valid(raise_exception=True)
        return Response(self.get_serializer(serializer.save()).data)

    def partial_update(self, request: Request, pk: int) -> Response:
        return self.update(request, pk, partial=True)
