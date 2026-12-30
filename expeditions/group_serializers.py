from datetime import datetime
from functools import cached_property
from typing import Any
from uuid import UUID

from django.utils.timezone import now as current_time
from rest_framework import serializers

from core.management_api import AdminPageSerializer, StrictSerializer
from maze.models import ObjectType
from maze.serializers import JsonInteger
from users.models import Role, User, codeforces_handle
from users.serializers import AvatarSerializer, PositivePageField

from .game_rules import midnight
from .group_services import MAX_BALANCE, MAX_STEPS, describe_group
from .models import Assignment, AutomaticGrant, StepGrant, StudyGroup


class GroupListQuerySerializer(StrictSerializer):
    page = PositivePageField(min_value=1, default=1)
    page_size = PositivePageField(min_value=1, max_value=100, default=10)
    search = serializers.CharField(default="", allow_blank=True, max_length=150)


class GroupPersonSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    username = serializers.CharField()
    first_name = serializers.CharField()
    last_name = serializers.CharField()


class GroupRowSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    allow_squads = serializers.BooleanField()
    creator = GroupPersonSerializer(
        read_only=True, allow_null=True, help_text="Кто создал группу. При смене учителя сохраняется.",
    )
    teacher = GroupPersonSerializer(allow_null=True)
    student_count = serializers.IntegerField()
    maze_count = serializers.IntegerField()


class GroupPageSerializer(AdminPageSerializer):
    results = GroupRowSerializer(many=True)


class StudentIdentitySerializer(GroupPersonSerializer):
    avatar = AvatarSerializer(allow_null=True)
    can_view_stats = serializers.BooleanField(help_text="Характеристики доступны только у действующих учеников.")


class GroupStudentSerializer(StudentIdentitySerializer):
    steps = serializers.IntegerField(min_value=0)
    coins = serializers.IntegerField(min_value=0)
    points = serializers.IntegerField(min_value=0)


class PositionsQuerySerializer(StrictSerializer):
    assignment_id = PositivePageField(
        min_value=1, max_value=2**63 - 1, help_text="ID назначения из очереди этой группы.",
    )
    student_id = PositivePageField(
        min_value=1, max_value=2**63 - 1, required=False,
        help_text="Дополнительно показать обычные сундуки выбранного ученика.",
    )


class StudentPositionSerializer(StudentIdentitySerializer):
    position = serializers.IntegerField(allow_null=True, help_text="Индекс клетки или null до первого хода.")
    moves = serializers.IntegerField(min_value=0)
    finished_at = serializers.DateTimeField(allow_null=True)
    in_battle = serializers.BooleanField()
    respawn_pending = serializers.BooleanField(help_text="После поражения ученик ещё не подтвердил возвращение.")
    locked = serializers.BooleanField(help_text="Ждём закрытия предыдущей карты.")


class EncounterPositionSerializer(serializers.Serializer):
    type = serializers.ChoiceField(choices=[ObjectType.MONSTER, ObjectType.CHEST])
    index = serializers.IntegerField(min_value=0)
    monster_id = serializers.IntegerField(min_value=1, required=False, help_text="Отсутствует у старых пустых сундуков.")


class StudentEncountersSerializer(serializers.Serializer):
    student_id = serializers.IntegerField()
    objects = EncounterPositionSerializer(many=True)


class GroupPositionsSerializer(serializers.Serializer):
    group_id = serializers.IntegerField()
    group_name = serializers.CharField()
    maze_id = serializers.IntegerField()
    assignment_id = serializers.IntegerField()
    closed = serializers.BooleanField()
    students = StudentPositionSerializer(many=True)
    monsters = EncounterPositionSerializer(many=True)
    encounters = StudentEncountersSerializer(required=False)


class GroupProgressSerializer(serializers.Serializer):
    student_id = serializers.IntegerField()
    moves = serializers.IntegerField()
    finished_at = serializers.DateTimeField(allow_null=True)


class GroupAssignmentSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    maze_id = serializers.IntegerField()
    code = serializers.CharField(source="maze.code")
    name = serializers.CharField(source="maze.name", allow_blank=True)
    width = serializers.IntegerField(source="maze.width")
    height = serializers.IntegerField(source="maze.height")
    path_length = serializers.IntegerField(source="maze.path_length")
    winner = serializers.CharField(source="winner_name", allow_null=True)
    winners = serializers.ListField(source="winner_names", child=serializers.CharField())
    won_at = serializers.DateTimeField(allow_null=True)
    closes_at = serializers.SerializerMethodField(help_text="Вторая полночь после первого финиша.")
    closed = serializers.SerializerMethodField()
    progress = GroupProgressSerializer(many=True)

    @cached_property
    def day_start(self) -> datetime:
        # Как при проверке очереди ученика, все назначения сравниваем с одной границей дня.
        return midnight(current_time())

    def get_closes_at(self, obj: Assignment) -> datetime | None:
        return obj.closes_at

    def get_closed(self, obj: Assignment) -> bool:
        return obj.is_closed(self.day_start)


class GroupInvitationSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    student = GroupPersonSerializer()


class GroupDetailSerializer(GroupRowSerializer):
    students = GroupStudentSerializer(many=True)
    players = GroupPersonSerializer(
        many=True, read_only=True, help_text="Дополнительные игроки без создателя и назначенного учителя.",
    )
    invitations = GroupInvitationSerializer(many=True)
    assignments = GroupAssignmentSerializer(many=True)

    def to_representation(self, instance: StudyGroup) -> dict[str, Any]:
        teacher = self.context["request"].user.role.code == Role.Code.TEACHER
        return super().to_representation(describe_group(instance, students_only=teacher))


class GroupWriteSerializer(StrictSerializer):
    name = serializers.CharField(max_length=150)
    allow_squads = serializers.BooleanField(
        required=False, help_text="Разрешить отряды из двух или трёх учеников. По умолчанию выключено.",
    )
    teacher_id = JsonInteger(
        min_value=1, max_value=2**63 - 1, allow_null=True, required=False,
        help_text="Только для администратора. Передайте null, чтобы снять учителя с группы.",
    )

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        if isinstance(data, dict) and "name" in data and not isinstance(data["name"], str):
            raise serializers.ValidationError({"name": ["Введите название группы."]})
        if isinstance(data, dict) and "allow_squads" in data and not isinstance(data["allow_squads"], bool):
            raise serializers.ValidationError({"allow_squads": ["Передайте true или false."]})
        return super().to_internal_value(data)


class GroupPlayerSerializer(StrictSerializer):
    username = serializers.CharField(max_length=151)
    handle_error = "Введите хендл учителя или администратора."

    def validate_username(self, value: str) -> str:
        username = User.normalize_username(codeforces_handle(value))
        if not isinstance(self.initial_data["username"], str) or not 1 <= len(username) <= 150:
            raise serializers.ValidationError(self.handle_error)
        return username


class InviteStudentSerializer(GroupPlayerSerializer):
    handle_error = "Введите хендл ученика."


class UniqueIds(serializers.ListField):
    child = JsonInteger(min_value=1, max_value=2**63 - 1)

    def to_internal_value(self, data: Any) -> list[int]:
        ids = super().to_internal_value(data)
        if len(set(ids)) != len(ids):
            raise serializers.ValidationError("Каждый идентификатор укажите один раз.")
        return ids


class GroupStudentsSerializer(StrictSerializer):
    student_ids = UniqueIds(allow_empty=False, max_length=1000)


class GroupMazesSerializer(StrictSerializer):
    maze_ids = UniqueIds(allow_empty=False, max_length=1000)


class RequestIdField(serializers.UUIDField):
    def to_internal_value(self, data: Any) -> UUID:
        # UUIDField допускает целые числа (в том числе true), а клиент передаёт строку UUID.
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class GroupGrantSerializer(StrictSerializer):
    student_id = JsonInteger(min_value=1, max_value=2**63 - 1)
    resource = serializers.ChoiceField(choices=StepGrant.Resource.choices, default=StepGrant.Resource.STEPS)
    amount = JsonInteger(
        min_value=-MAX_STEPS, max_value=MAX_STEPS,
        help_text="Положительное число для выдачи, отрицательное для списания. Ноль запрещён.",
    )
    request_id = RequestIdField(help_text="Повтор запроса требует того же UUID.")

    def validate_amount(self, value: int) -> int:
        if value == 0:
            raise serializers.ValidationError("Сумма операции не может быть нулевой.")
        return value


class GrantHistoryQuerySerializer(StrictSerializer):
    page = PositivePageField(min_value=1, max_value=2**31 - 1, default=1)
    page_size = PositivePageField(min_value=1, max_value=100, default=10)
    resource = serializers.ChoiceField(choices=StepGrant.Resource.choices, required=False)
    source = serializers.ChoiceField(choices=["MANUAL", "AUTO", "ALL"], default="MANUAL")


class GrantEntrySerializer(serializers.Serializer):
    request_id = serializers.UUIDField()
    created_at = serializers.DateTimeField(allow_null=True)
    student_id = serializers.IntegerField()
    administrator = serializers.CharField(
        source="issuer", allow_null=True, help_text="Хендл учителя или администратора при ручной операции.",
    )
    source = serializers.ChoiceField(choices=["MANUAL", *AutomaticGrant.Source.values])
    detail = serializers.CharField(allow_blank=True)
    group_id = serializers.IntegerField(allow_null=True)
    group_name = serializers.CharField(allow_null=True)
    resource = serializers.ChoiceField(choices=StepGrant.Resource.choices)
    amount = serializers.IntegerField(
        min_value=-MAX_STEPS, max_value=MAX_BALANCE, help_text="Списание отображается со знаком минус.",
    )


class GrantHistoryPageSerializer(AdminPageSerializer):
    results = GrantEntrySerializer(many=True)
