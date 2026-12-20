from typing import Any

from rest_framework import serializers

from core.management_api import AdminPageSerializer, StrictSerializer
from users.serializers import PositivePageField

from .limits import MAX_CELLS, MAX_SIDE, MIN_SIDE
from .models import Generation, Maze, MazeStatus, ObjectType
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
        min_value=1, max_value=2**63 - 1, required=False, help_text="Только для MONSTER."
    )

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        if (attrs["type"] == ObjectType.MONSTER) != ("monster_id" in attrs):
            raise serializers.ValidationError(
                {"monster_id": ["ID шаблона нужен только для монстра."]}
            )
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


class MazeCreateSerializer(MazeLayoutSerializer):
    status = serializers.ChoiceField(choices=WRITABLE_STATUSES)
    generation = serializers.ChoiceField(choices=Generation.choices, default=Generation.MANUAL)
    min_path = JsonInteger(
        min_value=1, max_value=MAX_CELLS - 1, default=None, allow_null=True,
        help_text="Исходный параметр генерации. Для MANUAL передайте null.",
    )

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
        return save_maze(None, **validated_data)


class MazeRevisionSerializer(StrictSerializer):
    revision = JsonInteger(min_value=1, help_text="Версия из последнего ответа сервера.")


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


class MazeGenerateSerializer(MazeDimensionsSerializer):
    min_path = JsonInteger(min_value=1, max_value=MAX_CELLS - 1, help_text="Минимум шагов.")
    camps = JsonInteger(min_value=0, max_value=MAX_CELLS - 2, default=0)
    chests = JsonInteger(min_value=0, max_value=MAX_CELLS - 2, default=0)
    merchants = JsonInteger(min_value=0, max_value=MAX_CELLS - 2, default=0)
    monsters = MonsterCountSerializer(many=True, default=list, max_length=MAX_CELLS - 2)
    seed = JsonInteger(min_value=0, max_value=2**32 - 1, required=False)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        size = attrs["width"] * attrs["height"]
        if attrs["min_path"] >= size:
            raise serializers.ValidationError({"min_path": ["Путь длиннее доступного поля."]})
        monsters = attrs["monsters"]
        ids = {row["monster_id"] for row in monsters}
        if len(ids) != len(monsters):
            raise serializers.ValidationError({"monsters": ["Объедините одинаковых монстров."]})
        count = attrs["camps"] + attrs["chests"] + attrs["merchants"]
        # Старт и финиш занимают две отдельные клетки.
        if count + sum(row["count"] for row in monsters) > size - 2:
            raise serializers.ValidationError("На поле не хватает клеток для всех объектов.")
        check_monsters(ids, lock=False, field="monsters")
        return attrs


class MazeMonsterSerializer(MonsterCountSerializer):
    name = serializers.CharField(source="monster.name")


class MazeRowSerializer(serializers.ModelSerializer):
    code = serializers.CharField(read_only=True)
    monsters = MazeMonsterSerializer(many=True)

    class Meta:
        model = Maze
        fields = (
            "id", "code", "revision", "status", "width", "height", "path_length",
            "camps", "chests", "merchants", "monsters",
        )
        read_only_fields = fields


class MazeDetailSerializer(MazeRowSerializer):
    walls = serializers.ListField(child=serializers.IntegerField(min_value=0, max_value=3))
    objects = MazeObjectSerializer(many=True, source="placements")

    class Meta(MazeRowSerializer.Meta):
        fields = (*MazeRowSerializer.Meta.fields, "walls", "objects", "generation", "min_path")
        read_only_fields = fields


class MazePageSerializer(AdminPageSerializer):
    results = MazeRowSerializer(many=True)


class MazeListQuerySerializer(StrictSerializer):
    page = PositivePageField(min_value=1, default=1)
    page_size = PositivePageField(min_value=1, max_value=100, default=10)
    search = serializers.CharField(default="", allow_blank=True, max_length=64, help_text="Код карты.")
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
