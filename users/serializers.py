from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from psycopg2.errors import UniqueViolation
from rest_framework import serializers
from rest_framework.validators import UniqueValidator

from .models import Role, User, UserAvatar, codeforces_handle


class AvatarSerializer(serializers.ModelSerializer):
    """Внешность назначает сервер. Рамка moss доступна только владельцу личного аватара."""

    class Meta:
        model = UserAvatar
        fields = ("dice_type", "color", "accessory", "frame")
        read_only_fields = fields


class AvatarSettingsSerializer(serializers.Serializer):
    follow_cursor = serializers.BooleanField()
    idle_animation = serializers.BooleanField()

    def to_internal_value(self, data: object) -> dict[str, bool]:
        if not isinstance(data, dict) or not data:
            raise serializers.ValidationError({
                "non_field_errors": ["Передай хотя бы одну настройку аватара."],
            })

        # По умолчанию DRF игнорирует лишние поля и преобразует строки и числа в bool.
        errors = {}
        for field, value in data.items():
            if field not in self.fields:
                errors[field] = ["Неизвестная настройка аватара."]
            elif not isinstance(value, bool):
                errors[field] = ["Допустимы только true и false."]
        if errors:
            raise serializers.ValidationError(errors)
        return super().to_internal_value(data)


class CurrentUserSerializer(serializers.ModelSerializer):
    role = serializers.ChoiceField(source="role.code", choices=Role.Code.choices, read_only=True)
    registration_status = serializers.ChoiceField(
        choices=User.RegistrationStatus.choices, allow_null=True, read_only=True,
    )
    avatar = AvatarSerializer(read_only=True)
    avatar_settings = AvatarSettingsSerializer(source="avatar", read_only=True)

    class Meta:
        model = User
        fields = ("id", "username", "role", "registration_status", "avatar", "avatar_settings")


class LoginSerializer(serializers.Serializer):
    username = serializers.CharField(max_length=150)
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate_username(self, value: str) -> str:
        # Старые пользователи могли зарегистрироваться с @. Их логины продолжают работать.
        if value.startswith("@") and not User.objects.filter(username=value).exists():
            return codeforces_handle(value)
        return value


class CodeforcesHandleField(serializers.CharField):
    def to_internal_value(self, data: Any) -> str:
        # Нормализация до UniqueValidator запрещает отдельную регистрацию @name и name.
        handle = codeforces_handle(super().to_internal_value(data))
        if not handle:
            raise serializers.ValidationError("Укажите хендл Codeforces.")
        # До нормализации такие аккаунты могли быть сохранены с префиксом.
        legacy = User.objects.filter(username__iexact="@" + handle)
        if self.parent.instance is not None:
            legacy = legacy.exclude(pk=self.parent.instance.pk)
        if legacy.exists():
            raise serializers.ValidationError("Этот хендл уже занят.")
        return handle


class UserProfileFieldsSerializer(serializers.Serializer):
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)
    username = CodeforcesHandleField(
        label="Хендл Codeforces",
        max_length=150,
        validators=[
            UniqueValidator(
                queryset=User.objects.all(),
                lookup="iexact",
                message="Этот хендл уже занят.",
            ),
        ],
    )


def validate_user_password(password: str, user: User) -> None:
    try:
        validate_password(password, user=user)
    except DjangoValidationError as exc:
        raise serializers.ValidationError({"password": exc.messages}) from exc


@contextmanager
def handle_username_conflict() -> Iterator[None]:
    try:
        with transaction.atomic():
            yield
    except IntegrityError as exc:
        cause = exc.__cause__
        if isinstance(cause, UniqueViolation) and cause.diag.constraint_name in {
            "users_user_username_key",
            "users_username_lower_unique",
        }:
            raise serializers.ValidationError(
                {"username": ["Этот хендл уже занят."]}
            ) from exc
        raise


class UserCreateSerializer(UserProfileFieldsSerializer):
    password = serializers.CharField(write_only=True, trim_whitespace=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        candidate = User(
            username=attrs["username"],
            first_name=attrs["first_name"],
            last_name=attrs["last_name"],
        )
        validate_user_password(attrs["password"], candidate)
        return attrs

    def create(self, validated_data: dict[str, Any]) -> User:
        role = Role.objects.get(code=validated_data.pop("role"))
        with handle_username_conflict():
            return User.objects.create_user(role=role, **validated_data)


class RegistrationSerializer(UserCreateSerializer):
    role = serializers.HiddenField(default=Role.Code.GUEST)


class AccessTokenResponseSerializer(serializers.Serializer):
    access = serializers.CharField(read_only=True)


class DetailErrorSerializer(serializers.Serializer):
    detail = serializers.CharField()


class RegistrationRequestSerializer(serializers.ModelSerializer):
    avatar = AvatarSerializer(read_only=True, allow_null=True)
    registration_status = serializers.ChoiceField(
        choices=User.RegistrationStatus.choices, allow_null=True, read_only=True,
    )

    class Meta:
        model = User
        fields = ("id", "username", "first_name", "last_name", "avatar", "registration_status")
        read_only_fields = fields


class PositivePageField(serializers.IntegerField):
    def to_internal_value(self, data: float | int | str) -> int:
        # IntegerField по умолчанию принимает в том числе "1.0".
        if isinstance(data, str) and not (data.isascii() and data.isdecimal()):
            self.fail("invalid")
        return super().to_internal_value(data)


class RegistrationListQuerySerializer(serializers.Serializer):
    status = serializers.ChoiceField(
        choices=["APPROVED", *User.RegistrationStatus.values],
        default=User.RegistrationStatus.PENDING.value,
        help_text="APPROVED — ученики, PENDING — открытые заявки, REJECTED — отказы.",
    )
    search = serializers.CharField(
        default="", allow_blank=True,
        help_text="Часть имени, фамилии, полного имени или хендла. Регистр и начальный @ не важны.",
    )
    page = PositivePageField(min_value=1, default=1, help_text="Номер страницы с 1.")
    page_size = PositivePageField(
        min_value=1, max_value=100, default=10, help_text="Количество строк на странице.",
    )

    def validate_search(self, value: str) -> str:
        return value.removeprefix("@").strip()


class RegistrationPageSerializer(serializers.Serializer):
    count = serializers.IntegerField(min_value=0, help_text="Всего совпадений до разбивки на страницы.")
    pending_count = serializers.IntegerField(
        min_value=0, help_text="Все открытые заявки независимо от вкладки, поиска и страницы.",
    )
    results = RegistrationRequestSerializer(many=True)
