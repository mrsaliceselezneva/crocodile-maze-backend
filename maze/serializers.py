from typing import Any

from rest_framework import serializers

from core.management_api import AdminPageSerializer, StrictSerializer
from users.models import Role, User
from users.serializers import PositivePageField

from .limits import MAX_CELLS, MAX_SIDE, MIN_SIDE
from .models import Generation, Maze, MazeStatus, ObjectType
from .routes import SYMBOLS
from .services import check_layout, check_monsters, save_maze


class JsonInteger(serializers.IntegerField):
    # Не принимаем true, строки или дробные числа вместо индексов и битовых масок.
    def to_internal_value(self, data: Any) -> int:
        if type(data) is not int:
            raise serializers.ValidationError("Ожидается целое число.")
        return data


class MazeObjectSerializer(StrictSerializer):
    index = JsonInteger(min_value=0, max_value=MAX_CELLS - 1)
    type = serializers.ChoiceField(choices=ObjectType.choices)
    monster_id = JsonInteger(
        min_value=1, max_value=2**63 - 1, required=False,
        help_text=(
            "При записи MONSTER требует ID обычного монстра, CHEST — ID мимика. "
            "У старых сундуков ID может отсутствовать при чтении."
        ),
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        kind = attrs["type"]
        if kind == ObjectType.CHEST and "monster_id" not in attrs:
            raise serializers.ValidationError({"monster_id": ["Выберите мимика для сундука."]})
        if kind == ObjectType.MONSTER and "monster_id" not in attrs:
            raise serializers.ValidationError({"monster_id": ["Выберите монстра."]})
        if kind not in (ObjectType.MONSTER, ObjectType.CHEST) and "monster_id" in attrs:
            raise serializers.ValidationError({"monster_id": ["Для этой клетки шаблон не нужен."]})
        return attrs


class MazeDimensionsSerializer(StrictSerializer):
    width = JsonInteger(min_value=MIN_SIDE, max_value=MAX_SIDE)
    height = JsonInteger(min_value=MIN_SIDE, max_value=MAX_SIDE)


class MazeLayoutSerializer(MazeDimensionsSerializer):
    walls = serializers.ListField(
        child=JsonInteger(min_value=0, max_value=3),
        max_length=MAX_CELLS,
        help_text="Индекс y × width + x от левого нижнего угла. Бит 1 справа, бит 2 сверху.",
    )
    objects = MazeObjectSerializer(many=True, max_length=MAX_CELLS)


WRITABLE_STATUSES = [(s.value, s.label) for s in (MazeStatus.DRAFT, MazeStatus.READY)]


class MazeNameField(serializers.CharField):
    def __init__(self, **kwargs: Any):
        super().__init__(max_length=100, allow_blank=True, **kwargs)

    def to_internal_value(self, data: Any) -> str:
        if not isinstance(data, str):
            raise serializers.ValidationError("Название должно быть строкой.")
        return super().to_internal_value(data)


class MazeCreateSerializer(MazeLayoutSerializer):
    name = MazeNameField(required=False)
    doors_enabled = serializers.BooleanField(required=False, help_text="При сохранении расставить двери и ключи.")
    status = serializers.ChoiceField(choices=WRITABLE_STATUSES)
    generation = serializers.ChoiceField(choices=Generation.choices, default=Generation.MANUAL)
    min_path = JsonInteger(
        min_value=1, max_value=MAX_CELLS - 1, default=None, allow_null=True,
        help_text="Исходный параметр генерации. Для MANUAL передайте null.",
    )

    def validate_doors_enabled(self, value: bool) -> bool:
        if not isinstance(self.initial_data["doors_enabled"], bool):
            raise serializers.ValidationError("Передайте true или false.")
        return value

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        width, height = attrs["width"], attrs["height"]
        if self.instance and (self.instance.width, self.instance.height) != (width, height):
            raise serializers.ValidationError({"width": ["Размеры карты менять нельзя."]})
        minimum = attrs["min_path"]
        if (attrs["generation"] == Generation.MANUAL) != (minimum is None):
            raise serializers.ValidationError(
                {"min_path": ["Для ручной карты укажите null, для генерации — число шагов."]}
            )
        if minimum is not None and minimum >= width * height:
            raise serializers.ValidationError({"min_path": ["Путь длиннее доступного поля."]})
        attrs["path_length"] = check_layout(
            width, height, attrs["walls"], attrs["objects"], ready=attrs["status"] == MazeStatus.READY
        )
        return attrs

    def create(self, validated_data: dict[str, Any]) -> Maze:
        return save_maze(None, owner=self.context["request"].user, **validated_data)


class MazeRevisionSerializer(StrictSerializer):
    revision = JsonInteger(min_value=1, help_text="Версия из последнего ответа сервера.")
    name = MazeNameField(required=False)


class MazeRenameSerializer(MazeRevisionSerializer):
    name = MazeNameField(help_text="Пустая строка возвращает отображение по коду.")


class MazeDeleteQuerySerializer(StrictSerializer):
    revision = PositivePageField(
        min_value=1, required=False, help_text="Удалить только при совпадении версии."
    )


class MazeUpdateSerializer(MazeCreateSerializer, MazeRevisionSerializer):
    def update(self, instance: Maze, validated_data: dict[str, Any]) -> Maze:
        return save_maze(instance, **validated_data)


class MonsterCountSerializer(StrictSerializer):
    monster_id = JsonInteger(min_value=1, max_value=2**63 - 1)
    count = JsonInteger(min_value=1, max_value=MAX_CELLS - 2)


class MazeCountsSerializer(StrictSerializer):
    camps = JsonInteger(min_value=0, max_value=MAX_CELLS - 2, default=0)
    merchants = JsonInteger(min_value=0, max_value=MAX_CELLS - 2, default=0)
    monsters = MonsterCountSerializer(many=True, default=list, max_length=MAX_CELLS - 2)
    mimics = MonsterCountSerializer(many=True, default=list, max_length=MAX_CELLS - 2)
    seed = JsonInteger(min_value=0, max_value=2**32 - 1, required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        size = attrs["width"] * attrs["height"]
        monsters = attrs["monsters"]
        mimics = attrs["mimics"]
        monster_ids = {row["monster_id"] for row in monsters}
        mimic_ids = {row["monster_id"] for row in mimics}
        if len(monster_ids) != len(monsters):
            raise serializers.ValidationError({"monsters": ["Объедините одинаковых монстров."]})
        if len(mimic_ids) != len(mimics):
            raise serializers.ValidationError({"mimics": ["Объедините одинаковых мимиков."]})
        count = attrs["camps"] + attrs["merchants"]
        # Старт и финиш занимают две отдельные клетки.
        if count + sum(row["count"] for row in monsters + mimics) > size - 2:
            raise serializers.ValidationError("На поле не хватает клеток для всех объектов.")
        strong = check_monsters(monster_ids, mimic_ids, for_save=False)
        attrs["strong_radii"] = {pk: monster.radius for pk, monster in strong.items()}
        return attrs


class MazeGenerateSerializer(MazeCountsSerializer, MazeDimensionsSerializer):
    min_path = JsonInteger(min_value=1, max_value=MAX_CELLS - 1, help_text="Минимум шагов.")
    chests = JsonInteger(
        min_value=0, max_value=0, required=False,
        help_text="Устаревший параметр. Допустим только 0. Для сундуков используйте mimics.",
        error_messages={"max_value": "Выберите мимиков для сундуков в списке mimics."},
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if attrs["min_path"] >= attrs["width"] * attrs["height"]:
            raise serializers.ValidationError({"min_path": ["Путь длиннее доступного поля."]})
        attrs.pop("chests", None)
        return super().validate(attrs)


class MazePopulateSerializer(MazeCountsSerializer, MazeLayoutSerializer):
    keys = serializers.ListField(
        child=JsonInteger(min_value=0, max_value=MAX_CELLS - 1), max_length=len(SYMBOLS),
        default=list, help_text="Занятые ключами клетки, которые нужно оставить свободными.",
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        width, height = attrs["width"], attrs["height"]
        check_layout(width, height, attrs["walls"], attrs["objects"], ready=True)
        if any(key >= width * height for key in attrs["keys"]):
            raise serializers.ValidationError({"keys": ["Ключ за пределами карты."]})
        if not any(attrs[field] for field in ("camps", "merchants", "monsters", "mimics")):
            raise serializers.ValidationError("Выберите хотя бы один объект для расстановки.")
        return super().validate(attrs)


class MazeAdditionsSerializer(serializers.Serializer):
    objects = MazeObjectSerializer(many=True, read_only=True)


class MazeMonsterSerializer(MonsterCountSerializer):
    name = serializers.CharField(source="monster.name")


class MazeCreatorSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ("id", "username", "first_name", "last_name")
        read_only_fields = fields


class MazeRowSerializer(serializers.ModelSerializer):
    code = serializers.CharField(read_only=True)
    creator = MazeCreatorSerializer(
        source="owner", read_only=True, allow_null=True, help_text="Кто создал эту карту или её копию.",
    )
    can_edit = serializers.SerializerMethodField(
        help_text="Владелец или администратор. Для IN_USE доступны переименование, копирование и чтение.",
    )
    monsters = MazeMonsterSerializer(many=True, source="regular_monsters", read_only=True)
    mimics = MazeMonsterSerializer(many=True, read_only=True)
    chests = serializers.IntegerField(
        read_only=True, help_text="Все сундуки, включая старые без выбранного мимика."
    )

    def get_can_edit(self, instance: Maze) -> bool:
        user = self.context["request"].user
        return user.role.code == Role.Code.ADMIN or instance.owner_id == user.pk

    def to_representation(self, instance: Maze) -> dict[str, Any]:
        row = super().to_representation(instance)
        row["chests"] += sum(link["count"] for link in row["mimics"])
        return row

    class Meta:
        model = Maze
        fields = (
            "id", "code", "name", "creator", "can_edit", "revision", "status", "width", "height", "path_length",
            "camps", "chests", "merchants", "monsters", "mimics", "doors_enabled",
        )
        read_only_fields = fields


class DoorPlacementSerializer(serializers.Serializer):
    a = serializers.IntegerField(min_value=0)
    b = serializers.IntegerField(min_value=0)
    key = serializers.IntegerField(min_value=0)
    symbol = serializers.ChoiceField(choices=SYMBOLS)


class MazeDetailSerializer(MazeRowSerializer):
    doors = DoorPlacementSerializer(many=True, read_only=True)
    walls = serializers.ListField(child=serializers.IntegerField(min_value=0, max_value=3))
    objects = MazeObjectSerializer(many=True, source="placements")

    def to_representation(self, instance: Maze) -> dict[str, Any]:
        data = super().to_representation(instance)
        # В старых схемах мимик мог быть MONSTER, а тип шаблона могли сменить позднее.
        # Нормализуем только ответ. Сундуки без привязки остаются без ID.
        mimics = {link["monster_id"] for link in data["mimics"]}
        for obj in data["objects"]:
            if obj.get("monster_id") is not None:
                obj["type"] = ObjectType.CHEST if obj["monster_id"] in mimics else ObjectType.MONSTER
        return data

    class Meta(MazeRowSerializer.Meta):
        fields = (*MazeRowSerializer.Meta.fields, "walls", "objects", "generation", "min_path", "doors")
        read_only_fields = fields


class MazePageSerializer(AdminPageSerializer):
    results = MazeRowSerializer(many=True)


class MazeListQuerySerializer(StrictSerializer):
    page = PositivePageField(min_value=1, default=1)
    page_size = PositivePageField(min_value=1, max_value=100, default=10)
    mine = serializers.BooleanField(default=False, help_text="Показать только карты, созданные вами.")
    search = serializers.CharField(default="", allow_blank=True, max_length=100, help_text="Код или часть названия.")
    ordering = serializers.ChoiceField(
        choices=[
            prefix + key
            for key in ("id", "width", "height", "path_length", "status")
            for prefix in ("", "-")
        ],
        default="-id",
    )
    status = serializers.CharField(
        allow_blank=True, required=False,
        help_text="Статусы через запятую (DRAFT, READY, IN_USE). Без фильтра видны все.",
    )

    def validate_status(self, value: str) -> set[str]:
        values = {part.strip() for part in value.split(",")} if value else set()
        if values.difference(MazeStatus.values):
            raise serializers.ValidationError("Неизвестный статус карты.")
        return values
