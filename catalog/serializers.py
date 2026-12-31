from math import isfinite
from typing import Any

from django.urls import reverse
from drf_spectacular.utils import extend_schema_field
from rest_framework import serializers

from core.management_api import (
    AdminPageSerializer,
    ListQuerySerializer,
    StrictModelSerializer,
    StrictSerializer,
    ordering_field,
)

from .models import (
    BOSS_MIN_INTELLECT,
    GUIDANCE_COST,
    PLAYABLE_CATEGORIES,
    SUMMONS,
    SUMMON_COST,
    UTILITY_SPELLS,
    ActionType,
    ArmorPart,
    ItemCategory,
    ItemRarity,
    ItemSize,
    ItemTemplate,
    MagicEffect,
    MonsterAttack,
    MonsterIntelligence,
    MonsterKind,
    MonsterTemplate,
)
from .pricing import MERCHANDISE, equipment_price, mimic_chance
from .services import AttackData, EffectData, save_item, save_monster
from .stats import ATTACK_DEFAULTS, STAT_CODES, attack_stats

# Граница хранения PositiveIntegerField в PostgreSQL.
MAX_CATALOG_INTEGER = 2**31 - 1


def check_json_types(data: object, **types: tuple[type, ...]) -> None:
    # До преобразований DRF различаем JSON-числа, строки и логические значения.
    if isinstance(data, dict):
        errors = {
            key: ["Неверный тип значения."]
            for key, allowed in types.items()
            if key in data and type(data[key]) not in allowed
        }
        if errors:
            raise serializers.ValidationError(errors)


class AllowedStatsField(serializers.ListField):
    child = serializers.ChoiceField(choices=STAT_CODES)

    def to_internal_value(self, data: Any) -> list[str]:
        values = super().to_internal_value(data)
        if len(set(values)) != len(values):
            raise serializers.ValidationError("Характеристики не должны повторяться.")
        return values


def validate_stats(attrs: dict, damaging: bool) -> None:
    if "allowed_stats" not in attrs:
        return
    if damaging and not attrs["allowed_stats"]:
        raise serializers.ValidationError({"allowed_stats": ["Выберите хотя бы одну характеристику."]})
    if not damaging and attrs["allowed_stats"]:
        raise serializers.ValidationError({"allowed_stats": ["Здесь характеристики не используются."]})


class ItemEffectSerializer(StrictSerializer):
    code = serializers.SlugField(
        max_length=64, help_text="Код эффекта, например poison для отравления или fire для огня."
    )
    value = serializers.FloatField()

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(data, code=(str,), value=(int, float))
        return super().to_internal_value(data)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # partial=True родителя не делает отдельные поля переданного эффекта необязательными.
        missing = {key: ["Обязательное поле."] for key in ("code", "value") if key not in attrs}
        if missing:
            raise serializers.ValidationError(missing)
        if not isfinite(attrs["value"]):
            raise serializers.ValidationError({"value": ["Введите конечное число."]})
        return attrs


ITEM_FIELDS = (
    "name",
    "description",
    "category",
    "armor_part",
    "rarity",
    "size",
    "action_type",
    "damage",
    "mana_cost",
    "magic_effect",
    "allowed_stats",
    "defense",
    "effects",
    "is_active",
)


class TemplateSerializer(serializers.ModelSerializer):
    image = serializers.SerializerMethodField()
    image_route: str

    @extend_schema_field(serializers.URLField(allow_null=True))
    def get_image(self, obj: ItemTemplate | MonsterTemplate) -> str | None:
        if not obj.image:
            return None
        url = reverse(self.image_route, kwargs={"pk": obj.pk})
        request = self.context.get("request")
        return request.build_absolute_uri(url) if request is not None else url


class ItemSerializer(TemplateSerializer):
    category = serializers.ChoiceField(choices=PLAYABLE_CATEGORIES, read_only=True)
    allowed_stats = AllowedStatsField(read_only=True)
    image_route = "admin-item-image"
    hands_required = serializers.IntegerField(
        read_only=True, help_text="Для оружия и щита 1 или 2 руки, для остальных предметов 0."
    )
    fits_in_pocket = serializers.BooleanField(
        read_only=True, help_text="В карман помещаются только маленькие предметы, кроме свитков."
    )
    effects = ItemEffectSerializer(many=True, read_only=True)
    merchant_price = serializers.SerializerMethodField()
    mimic_chance = serializers.SerializerMethodField()

    @extend_schema_field(serializers.IntegerField(min_value=0, max_value=100))
    def get_mimic_chance(self, obj: ItemTemplate) -> int:
        return mimic_chance(obj)

    @extend_schema_field(serializers.IntegerField(allow_null=True, min_value=1))
    def get_merchant_price(self, obj: ItemTemplate) -> int | None:
        if obj.category not in MERCHANDISE:
            return None
        return equipment_price(obj.rarity, obj.damage, obj.defense, obj.effects.count(), obj.magic_effect, obj.mana_cost)

    class Meta:
        model = ItemTemplate
        fields = (
            "id", *ITEM_FIELDS, "image", "equipment_slot", "hands_required", "fits_in_pocket",
            "is_usable", "is_equippable", "is_archived", "merchant_price", "mimic_chance",
            "created_at", "updated_at",
        )
        read_only_fields = fields

class ItemWriteSerializer(StrictModelSerializer):
    category = serializers.ChoiceField(choices=PLAYABLE_CATEGORIES)
    allowed_stats = AllowedStatsField(required=False, max_length=len(STAT_CODES))
    damage = serializers.IntegerField(
        min_value=0, max_value=MAX_CATALOG_INTEGER, allow_null=True, required=False,
        help_text=f"У оружия и атакующего свитка урон от 1. Укажите 0 для {', '.join(UTILITY_SPELLS)}.",
    )
    mana_cost = serializers.IntegerField(
        min_value=0, max_value=MAX_CATALOG_INTEGER, required=False,
        help_text="Создание Кованого стоит 0 маны, остальные свитки призыва и Путеводная звезда стоят 5.",
    )
    magic_effect = serializers.ChoiceField(choices=MagicEffect.choices, allow_blank=True, required=False)
    defense = serializers.IntegerField(
        min_value=1, max_value=MAX_CATALOG_INTEGER, allow_null=True, required=False,
        help_text="Защита. Обязательна у брони и щита.",
    )
    effects = ItemEffectSerializer(many=True, required=False)

    class Meta:
        model = ItemTemplate
        fields = ITEM_FIELDS

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(
            data,
            name=(str,),
            description=(str,),
            category=(str,),
            armor_part=(str,),
            rarity=(str,),
            size=(str,),
            action_type=(str,),
            damage=(int, type(None)),
            mana_cost=(int,),
            magic_effect=(str,),
            allowed_stats=(list,),
            defense=(int, type(None)),
            effects=(list,),
            is_active=(bool,),
        )
        return super().to_internal_value(data)

    def validate_effects(self, effects: list[EffectData]) -> list[EffectData]:
        if len({effect["code"] for effect in effects}) != len(effects):
            raise serializers.ValidationError("Коды эффектов предмета должны быть уникальными.")
        return effects

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        previous = getattr(self.instance, "category", None)
        category = attrs.get("category", previous)
        if category not in PLAYABLE_CATEGORIES:
            if set(attrs) == {"is_active"}:
                return attrs
            raise serializers.ValidationError({"category": ["Выберите категорию."]})

        spell = category == ItemCategory.SPELL
        if spell:
            if attrs.get("effects"):
                raise serializers.ValidationError({"effects": ["У свитка выберите один магический эффект."]})
            if attrs.get("allowed_stats") and attrs["allowed_stats"] != ["intellect"]:
                raise serializers.ValidationError({"allowed_stats": ["Свиток использует только интеллект."]})
            attrs.update(allowed_stats=["intellect"], action_type=ActionType.QUICK)
            if previous != ItemCategory.SPELL:
                # Убираем эффекты снаряжения при превращении его в свиток.
                attrs["effects"] = []
        else:
            validate_stats(attrs, category == ItemCategory.WEAPON)
            if previous == ItemCategory.SPELL:
                attrs.setdefault("allowed_stats", [])
                attrs.setdefault("magic_effect", "")
        effect = attrs.get("magic_effect", getattr(self.instance, "magic_effect", ""))
        if not spell and effect in (*UTILITY_SPELLS, MagicEffect.DRAIN):
            raise serializers.ValidationError({"magic_effect": ["Этот эффект доступен только на свитках."]})
        if effect == MagicEffect.GUIDANCE:
            attrs.update(mana_cost=GUIDANCE_COST, size=ItemSize.LARGE, rarity=ItemRarity.LEGENDARY)
        elif effect in SUMMONS:
            attrs["mana_cost"] = 0 if effect == MagicEffect.FORGED else SUMMON_COST
        elif spell and getattr(self.instance, "magic_effect", "") == MagicEffect.FORGED:
            # При смене рецепта на обычный свиток нельзя наследовать нулевую цену.
            attrs.setdefault("mana_cost", 1)
        if effect in UTILITY_SPELLS:
            if attrs.get("damage", 0) != 0:
                raise serializers.ValidationError({"damage": ["Этот свиток не наносит прямого урона. Укажите 0."]})
            attrs["damage"] = 0
        elif category in (ItemCategory.SPELL, ItemCategory.WEAPON):
            if not attrs.get("damage", getattr(self.instance, "damage", None)):
                raise serializers.ValidationError({"damage": ["Урон должен быть не меньше 1."]})
        if (spell or effect) and effect != MagicEffect.FORGED:
            if not attrs.get("mana_cost", getattr(self.instance, "mana_cost", 0)):
                raise serializers.ValidationError({"mana_cost": ["Расход маны должен быть не меньше 1."]})
        elif attrs.get("mana_cost"):
            raise serializers.ValidationError({"mana_cost": ["Укажите магический эффект или уберите расход маны."]})
        else:
            attrs["mana_cost"] = 0

        slot = {
            ItemCategory.WEAPON: "hands",
            ItemCategory.SHIELD: "hands",
            ItemCategory.ARMOR: "body",
        }.get(category, "")
        if category == ItemCategory.ARMOR:
            # Пустую привязку сохраняем у старой универсальной брони.
            if previous != ItemCategory.ARMOR:
                attrs.setdefault("armor_part", ArmorPart.BODY)
            part = attrs.get("armor_part", getattr(self.instance, "armor_part", ""))
            if not part and (previous != ItemCategory.ARMOR or self.instance.armor_part):
                raise serializers.ValidationError({"armor_part": ["Выберите часть брони."]})
            if part in (ArmorPart.HELMET, ArmorPart.BOOTS):
                if attrs.get("size", ItemSize.SMALL) != ItemSize.SMALL:
                    raise serializers.ValidationError({"size": ["Шлем и ботинки занимают одну ячейку."]})
                attrs["size"] = ItemSize.SMALL
        elif attrs.get("armor_part"):
            raise serializers.ValidationError({"armor_part": ["Только у брони есть часть экипировки."]})
        elif previous == ItemCategory.ARMOR:
            attrs["armor_part"] = ""
        if self.instance is None and category in (ItemCategory.WEAPON, ItemCategory.ARMOR):
            attrs.setdefault("size", ItemSize.LARGE)

        for field, categories, label in (
            ("damage", (ItemCategory.WEAPON, ItemCategory.SPELL), "урон"),
            ("defense", (ItemCategory.ARMOR, ItemCategory.SHIELD), "защиту"),
        ):
            if category in categories:
                if attrs.get(field, getattr(self.instance, field, None)) is None:
                    raise serializers.ValidationError({field: [f"Укажите {label}."]})
            elif attrs.get(field) is not None:
                raise serializers.ValidationError({field: ["Не подходит для этой категории."]})
            else:
                attrs[field] = None

        attrs.update(
            equipment_slot=slot,
            is_equippable=bool(slot),
            is_usable=spell,
        )
        return attrs

    def create(self, validated_data: dict[str, Any]) -> ItemTemplate:
        return save_item(None, **validated_data)

    def update(self, instance: ItemTemplate, validated_data: dict[str, Any]) -> ItemTemplate:
        return save_item(instance, **validated_data)


class ItemListQuerySerializer(ListQuerySerializer):
    boss_reward = serializers.BooleanField(
        required=False, help_text="true — только активные игровые предметы для награды босса.",
    )
    category = serializers.ChoiceField(choices=PLAYABLE_CATEGORIES, required=False)
    rarity = serializers.ChoiceField(choices=ItemTemplate.Rarity.choices, required=False)
    is_usable = serializers.BooleanField(required=False)
    is_equippable = serializers.BooleanField(required=False)
    equipment_slot = serializers.ChoiceField(choices=("hands", "body"), required=False)
    size = serializers.ChoiceField(choices=ItemSize.choices, required=False)
    action_type = serializers.ChoiceField(choices=ActionType.choices, required=False)
    is_archived = serializers.BooleanField(default=False, help_text="true — только архив.")
    ordering = ordering_field(
        "id", "name", "category", "rarity", "size", "action_type", "is_active", "created_at", "updated_at"
    )


class ItemPageSerializer(AdminPageSerializer):
    results = ItemSerializer(many=True)


class MonsterAttackSerializer(StrictModelSerializer):
    allowed_stats = AllowedStatsField(required=False, max_length=len(STAT_CODES))

    class Meta:
        model = MonsterAttack
        fields = ("effect", "description", "value", "speed", "allowed_stats")
        extra_kwargs = {"value": {"max_value": MAX_CATALOG_INTEGER}}

    def to_representation(self, instance):
        data = super().to_representation(instance)
        # У старых импортированных приёмов список пуст. В редакторе и в бою
        # показываем ту же характеристику, которую использует бросок.
        data["allowed_stats"] = attack_stats(instance)
        return data

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(
            data, description=(str,), effect=(str,), value=(int,), speed=(int,), allowed_stats=(list,)
        )
        return super().to_internal_value(data)

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        # PATCH шаблона заменяет список целиком. Обязательные поля проверяем и у вложенных строк.
        missing = {
            key: ["Обязательное поле."]
            for key, field in self.fields.items() if field.required and key not in attrs
        }
        if missing:
            raise serializers.ValidationError(missing)
        validate_stats(attrs, attrs["effect"] in ATTACK_DEFAULTS)
        return attrs


MONSTER_FIELDS = (
    "name",
    "description",
    "kind",
    "intelligence",
    *STAT_CODES,
    "radius",
    "health",
    "defense",
    "coins",
    "points",
    "attacks",
    "drop_item_id",
    "is_active",
)


class MonsterSerializer(TemplateSerializer):
    image_route = "admin-monster-image"
    attacks = MonsterAttackSerializer(many=True, read_only=True)
    drop_item_id = serializers.IntegerField(read_only=True, allow_null=True)
    drop_item_name = serializers.CharField(source="drop_item.name", read_only=True, allow_null=True)
    drop_item_available = serializers.BooleanField(read_only=True)
    drop_chance = serializers.IntegerField(
        read_only=True, min_value=0, max_value=100,
        help_text="У босса 100 %. Для мимика зависит от текущей цены оружия.",
    )

    class Meta:
        model = MonsterTemplate
        fields = (
            "id", *MONSTER_FIELDS, "image", "drop_item_name", "drop_item_available", "drop_chance",
            "is_archived", "created_at", "updated_at",
        )
        read_only_fields = fields


class MonsterWriteSerializer(StrictModelSerializer):
    attacks = MonsterAttackSerializer(many=True, allow_empty=False)
    radius = serializers.IntegerField(
        min_value=0, max_value=MAX_CATALOG_INTEGER, required=False,
        help_text="Для MOBILE, SMART и BOSS от 1 клетки, по умолчанию 3. Для STATIC и мимика 0.",
    )
    points = serializers.IntegerField(
        min_value=0, max_value=MAX_CATALOG_INTEGER, required=False,
        help_text="Баллы развития за победу. У босса не меньше одного, у всех остальных 0.",
    )
    drop_item_id = serializers.IntegerField(
        min_value=1, max_value=9_223_372_036_854_775_807, allow_null=True, required=False,
        help_text="Для босса выберите активный игровой предмет, для мимика — активное оружие.",
    )

    class Meta:
        model = MonsterTemplate
        fields = MONSTER_FIELDS
        extra_kwargs = {
            field: {"max_value": MAX_CATALOG_INTEGER} for field in (*STAT_CODES, "health", "defense", "coins")
        }

    def to_internal_value(self, data: Any) -> dict[str, Any]:
        check_json_types(
            data,
            name=(str,),
            description=(str,),
            kind=(str,),
            intelligence=(str,),
            strength=(int,),
            dexterity=(int,),
            intellect=(int,),
            radius=(int,),
            health=(int,),
            defense=(int,),
            coins=(int,),
            points=(int,),
            attacks=(list,),
            drop_item_id=(int, type(None)),
            is_active=(bool,),
        )
        # Сообщаем границу для босса и при нуле, до общей проверки положительных чисел.
        if isinstance(data, dict) and "intellect" in data:
            kind = data.get("kind", getattr(self.instance, "kind", MonsterKind.MONSTER))
            level = data.get("intelligence", getattr(self.instance, "intelligence", None))
            if kind == MonsterKind.MONSTER and level == MonsterIntelligence.BOSS and data["intellect"] < BOSS_MIN_INTELLECT:
                raise serializers.ValidationError(
                    {"intellect": [f"Интеллект босса должен быть не меньше {BOSS_MIN_INTELLECT}."]}
                )
        return super().to_internal_value(data)

    def validate_attacks(self, attacks: list[AttackData]) -> list[AttackData]:
        if not any(action["effect"] in ATTACK_DEFAULTS for action in attacks):
            raise serializers.ValidationError("Добавьте хотя бы одно действие с уроном.")
        return attacks

    def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
        kind = attrs.get("kind", getattr(self.instance, "kind", MonsterKind.MONSTER))
        intelligence = attrs.get("intelligence", getattr(self.instance, "intelligence", MonsterIntelligence.MOBILE))
        mimic = kind == MonsterKind.MIMIC
        boss = not mimic and intelligence == MonsterIntelligence.BOSS
        if mimic and attrs.get("intelligence") == MonsterIntelligence.BOSS:
            raise serializers.ValidationError({"intelligence": ["Мимик не может быть боссом."]})
        if not mimic and intelligence != MonsterIntelligence.STATIC and attrs.get("radius") == 0:
            raise serializers.ValidationError({"radius": ["Укажите радиус движения не меньше одной клетки."]})
        if boss:
            attrs.setdefault("intellect", max(BOSS_MIN_INTELLECT, getattr(self.instance, "intellect", 1)))
            if not attrs.get("points", getattr(self.instance, "points", 0)):
                raise serializers.ValidationError({"points": ["Укажите хотя бы один балл развития за победу."]})
        elif attrs.get("points", 0):
            raise serializers.ValidationError({"points": ["Баллы развития можно назначить только за босса."]})
        else:
            attrs["points"] = 0

        if not mimic and not boss:
            if attrs.get("drop_item_id") is not None:
                raise serializers.ValidationError(
                    {"drop_item_id": ["Предмет можно назначить только боссу или мимику."]}
                )
            # При смене типа очищаем прежнюю награду, даже если PATCH содержит только kind.
            attrs.pop("drop_item_id", None)
            attrs.update(drop_item=None)
            return attrs

        previous = getattr(self.instance, "drop_item_id", None)
        item_id = attrs.pop("drop_item_id", previous)
        if item_id is None:
            message = "Выберите предмет за победу над боссом." if boss else "Выберите оружие для мимика."
            raise serializers.ValidationError({"drop_item_id": [message]})
        # У старых мимиков может сохраниться ссылка на недоступный предмет.
        # При смене типа проверяем заново, даже если передали тот же ID.
        if boss or item_id != previous or getattr(self.instance, "kind", None) != MonsterKind.MIMIC:
            categories = PLAYABLE_CATEGORIES if boss else [ItemCategory.WEAPON]
            if boss and item_id == previous and self.instance.is_boss:
                # Ранее назначенное зелье продолжает выпадать у его прежнего босса.
                categories = [*categories, ItemCategory.CONSUMABLE]
            try:
                attrs["drop_item"] = ItemTemplate.objects.select_for_update().get(
                    pk=item_id, is_active=True, is_archived=False,
                    category__in=categories,
                )
            except ItemTemplate.DoesNotExist:
                message = "Выберите активный игровой предмет вне архива." if boss else "Выберите активное оружие вне архива."
                raise serializers.ValidationError({"drop_item_id": [message]}) from None
        return attrs

    def create(self, validated_data: dict[str, Any]) -> MonsterTemplate:
        return save_monster(None, **validated_data)

    def update(self, instance: MonsterTemplate, validated_data: dict[str, Any]) -> MonsterTemplate:
        return save_monster(instance, **validated_data)


class MonsterListQuerySerializer(ListQuerySerializer):
    kind = serializers.ChoiceField(choices=MonsterKind.choices, required=False)
    intelligence = serializers.ChoiceField(choices=MonsterIntelligence.choices, required=False)
    is_archived = serializers.BooleanField(default=False, help_text="true — только архив.")
    ordering = ordering_field(
        "id", "name", "kind", "intelligence", "radius", "health", "defense", "coins", "points", "is_active",
        "created_at", "updated_at",
    )


class MonsterPageSerializer(AdminPageSerializer):
    results = MonsterSerializer(many=True)
