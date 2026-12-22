from typing import Any

from django.contrib.auth.validators import UnicodeUsernameValidator
from rest_framework import serializers

from core.management_api import (
    AdminPageSerializer,
    ListQuerySerializer,
    StrictSerializer,
    ordering_field,
)

from .models import Role, User
from .registration import ADMISSION_ROLES
from .serializers import (
    RegistrationRequestSerializer,
    UserCreateSerializer,
    UserProfileFieldsSerializer,
    handle_username_conflict,
    validate_user_password,
)


class UserListQuerySerializer(ListQuerySerializer):
    role = serializers.ChoiceField(choices=Role.Code.choices, required=False)
    ordering = ordering_field(
        "id",
        "username",
        "first_name",
        "last_name",
        "role",
        "is_active",
        "date_joined",
        "last_login",
    )
    search = serializers.CharField(
        default="",
        allow_blank=True,
        max_length=301,
        help_text="Часть имени, фамилии, полного имени или хендла, в том числе с @.",
    )


class UserRowSerializer(RegistrationRequestSerializer):
    role = serializers.ChoiceField(source="role.code", choices=Role.Code.choices, read_only=True)

    class Meta:
        model = User
        fields = (*RegistrationRequestSerializer.Meta.fields, "role", "is_active")
        read_only_fields = fields


class UserDetailSerializer(UserRowSerializer):
    class Meta:
        model = User
        fields = (*UserRowSerializer.Meta.fields, "date_joined", "last_login")
        read_only_fields = fields


class UserPageSerializer(AdminPageSerializer):
    results = UserRowSerializer(many=True)


class AdminProfileSerializer(StrictSerializer):
    def validate_username(self, value: str) -> str:
        value = User.normalize_username(value)
        UnicodeUsernameValidator()(value)
        if len(value) > 150:
            raise serializers.ValidationError("Максимальная длина хендла — 150 символов.")
        return value


ADMISSION_ROLE_CHOICES = [(code.value, code.label) for code in ADMISSION_ROLES]


def admission_role_field() -> serializers.ChoiceField:
    return serializers.ChoiceField(
        choices=ADMISSION_ROLE_CHOICES,
        default=Role.Code.STUDENT.value,
        write_only=True,
        error_messages={"invalid_choice": "Выберите роль ученика или учителя."},
    )


class AdminUserCreateSerializer(UserCreateSerializer, AdminProfileSerializer):
    role = admission_role_field()


class DeleteUserSerializer(StrictSerializer):
    """Данные из строки, по которой администратор открыл подтверждение."""

    username = serializers.CharField(max_length=150, trim_whitespace=False)
    role = serializers.ChoiceField(choices=Role.Code.choices)
    registration_status = serializers.ChoiceField(
        choices=User.RegistrationStatus.choices, allow_null=True,
    )


class AdmissionSerializer(StrictSerializer):
    role = admission_role_field()

    @classmethod
    def parse_role(cls, data: Any) -> Role.Code:
        serializer = cls(data=data)
        serializer.is_valid(raise_exception=True)
        return Role.Code(serializer.validated_data["role"])


class ProfileEditSerializer(UserProfileFieldsSerializer, AdminProfileSerializer):
    def update(self, instance: User, validated_data: dict[str, Any]) -> User:
        with handle_username_conflict():
            for field, value in validated_data.items():
                setattr(instance, field, value)
            instance.save(update_fields=validated_data.keys())
        return instance


class SetPasswordSerializer(StrictSerializer):
    password = serializers.CharField(
        write_only=True, trim_whitespace=False, style={"input_type": "password"}
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        validate_user_password(attrs["password"], self.context["user"])
        return attrs
