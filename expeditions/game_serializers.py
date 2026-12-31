from rest_framework import serializers

from catalog.models import MonsterTemplate
from catalog.serializers import ItemEffectSerializer, MonsterSerializer
from core.management_api import StrictSerializer
from inventory.trade import BASIC_GOODS
from maze.models import ObjectType
from maze.routes import SYMBOLS
from maze.serializers import JsonInteger
from users.serializers import AvatarSerializer

from .game_rules import CAMP_ACTIONS, DIRECTION_CHOICES, GAME_ZONE, SQUAD_DIRECTIONS
from .progress import CompanionKind
from .stats import MAX_STAT


class GameMoveSerializer(StrictSerializer):
    direction = serializers.ChoiceField(choices=DIRECTION_CHOICES, help_text="Абсолютное направление на карте.")
    revision = JsonInteger(min_value=0, max_value=2**63 - 1)
    confirmed = serializers.BooleanField(required=False, help_text="Устаревший флаг. Войти на клетку с чужим боем нельзя.")

    def validate_confirmed(self, value):
        if type(self.initial_data["confirmed"]) is not bool:
            raise serializers.ValidationError("Подтверждение должно быть логическим значением.")
        return value


class SquadCommandSerializer(StrictSerializer):
    action = serializers.ChoiceField(choices=[
        "INVITE", "REVOKE", "ACCEPT", "DECLINE", "LEAVE", "CONFIRM", "CANCEL", "SKIP",
        "ELECT", "CONSENSUS", "NOTE", "OFFER", "RECEIVE", "REFUSE", "WITHDRAW",
    ])
    revision = JsonInteger(min_value=0, max_value=2**63 - 1)
    student_id = JsonInteger(min_value=1, max_value=2**63 - 1, required=False)
    item_id = JsonInteger(min_value=1, max_value=2**63 - 1, required=False)
    note = serializers.CharField(required=False, max_length=100, allow_blank=True)

    def validate(self, attrs):
        action = attrs["action"]
        if ("student_id" in attrs) != (action in ("INVITE", "REVOKE", "ELECT", "OFFER")):
            raise serializers.ValidationError({"student_id": ["Проверь, для кого предназначено действие."]})
        if ("item_id" in attrs) != (action in ("OFFER", "RECEIVE", "REFUSE", "WITHDRAW")):
            raise serializers.ValidationError({"item_id": ["Укажи предмет только для передачи."]})
        if ("note" in attrs) != (action == "NOTE"):
            raise serializers.ValidationError({"note": ["Проверь текст пометки."]})
        return attrs


class SquadPlayerSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    username = serializers.CharField()


class SquadMemberSerializer(SquadPlayerSerializer):
    companion_kind = serializers.ChoiceField(choices=CompanionKind.choices, allow_null=True)
    steps = serializers.IntegerField()
    avatar = AvatarSerializer(allow_null=True)


class CellmateSerializer(SquadPlayerSerializer):
    avatar = AvatarSerializer(allow_null=True)


class ProposalSerializer(serializers.Serializer):
    direction = serializers.ChoiceField(choices=SQUAD_DIRECTIONS)
    proposer_id = serializers.IntegerField()
    confirmed = serializers.ListField(child=serializers.IntegerField())
    until = serializers.DateTimeField()


class SquadBallotSerializer(serializers.Serializer):
    student_id = serializers.IntegerField()
    candidate_id = serializers.IntegerField(allow_null=True)


class SquadSignalSerializer(serializers.Serializer):
    student_id = serializers.IntegerField()
    direction = serializers.ChoiceField(choices=SQUAD_DIRECTIONS, allow_null=True)
    note = serializers.CharField(allow_blank=True)


class SquadGiftSerializer(serializers.Serializer):
    sender_id = serializers.IntegerField()
    recipient_id = serializers.IntegerField()
    item_id = serializers.IntegerField()
    name = serializers.CharField()
    until = serializers.DateTimeField()


class SquadSerializer(serializers.Serializer):
    leader_id = serializers.IntegerField(allow_null=True)
    ballots = SquadBallotSerializer(many=True)
    signals = SquadSignalSerializer(many=True)
    gift = SquadGiftSerializer(allow_null=True)
    steps = serializers.IntegerField(min_value=0, allow_null=True, help_text="Минимум личных шагов в отряде.")
    members = SquadMemberSerializer(many=True)
    cellmates = CellmateSerializer(many=True, help_text="Остальные ученики на клетке, включая занятых.")
    nearby = SquadPlayerSerializer(many=True)
    invited_by = SquadPlayerSerializer(allow_null=True)
    invited = SquadPlayerSerializer(many=True)
    proposal = ProposalSerializer(allow_null=True)
    turn_id = serializers.IntegerField(allow_null=True)
    order = serializers.ListField(child=serializers.IntegerField())
    can_skip = serializers.BooleanField()


ACTIONS = [
    "RAISE", "SUMMON", "GUIDANCE", "FORGE", "DISMISS", "COMPANION_ATTACK", "COMPANION_GUARD",
    "OPEN", "ATTACK", "CAST", "GUARD", "DEFEND", "DODGE", "FLEE", "SWAP", "END_TURN", "USE", "PITCH", "BUY", "TAKE", "LEAVE", "RESPAWN", *CAMP_ACTIONS,
]


class GameActionSerializer(StrictSerializer):
    revision = JsonInteger(min_value=0, max_value=2**63 - 1)
    action = serializers.ChoiceField(choices=ACTIONS)
    item_id = JsonInteger(
        min_value=min(BASIC_GOODS), max_value=2**63 - 1, required=False,
        help_text="Для BUY передайте ID из shop.buy. Отрицательные номера допустимы только при покупке.",
    )
    offer_index = JsonInteger(
        min_value=0, max_value=6, required=False,
        help_text="Для BUY номер конкретной позиции из shop.buy, в том числе при одинаковых предметах.",
    )
    sword_id = JsonInteger(min_value=1, max_value=2**63 - 1, required=False)
    shield_id = JsonInteger(min_value=1, max_value=2**63 - 1, required=False)
    confirmed = serializers.BooleanField(required=False, help_text="Подтверждение уничтожения меча и щита при ковке.")
    hand_id = JsonInteger(min_value=1, max_value=2**63 - 1, required=False)
    discard_ids = serializers.ListField(
        child=JsonInteger(min_value=1, max_value=2**63 - 1), max_length=2, required=False,
        help_text="Только для TAKE. До двух ID своих вещей для освобождения места.",
    )

    def validate(self, attrs):
        if attrs["action"] == "FORGE":
            if self.initial_data.get("confirmed") is not True:
                raise serializers.ValidationError({"confirmed": ["Подтверди уничтожение меча и щита."]})
            if not attrs.get("sword_id") or not attrs.get("shield_id") or attrs["sword_id"] == attrs["shield_id"]:
                raise serializers.ValidationError({"sword_id": ["Выбери меч и щит."]})
        elif {"sword_id", "shield_id", "confirmed"}.intersection(attrs):
            raise serializers.ValidationError({"confirmed": ["Материалы передают только для ковки."]})
        if "offer_index" in attrs and attrs["action"] != "BUY":
            raise serializers.ValidationError({"offer_index": ["Позицию торговца указывают только при покупке."]})
        if ("hand_id" in attrs) != (attrs["action"] == "SWAP"):
            raise serializers.ValidationError({"hand_id": ["Предмет в руке указывается только для обмена."]})
        if attrs["action"] in (
            "OPEN", "DODGE", "DEFEND", "FLEE", "END_TURN", "RESPAWN", *CAMP_ACTIONS,
            "DISMISS", "COMPANION_ATTACK", "COMPANION_GUARD",
        ):
            if "item_id" in attrs:
                raise serializers.ValidationError({"item_id": ["Для этого действия предмет не нужен."]})
        elif "item_id" not in attrs:
            raise serializers.ValidationError({"item_id": ["Укажите предмет."]})
        elif attrs["item_id"] < 0 and attrs["action"] != "BUY":
            raise serializers.ValidationError({"item_id": ["Укажите номер своего предмета."]})
        if attrs["action"] in ("TAKE", "LEAVE") and not attrs["item_id"]:
            raise serializers.ValidationError({"item_id": ["Укажите номер выпавшего предмета."]})
        if "discard_ids" in attrs:
            ids = attrs["discard_ids"]
            if attrs["action"] != "TAKE" or len(ids) != len(set(ids)):
                raise serializers.ValidationError(
                    {"discard_ids": ["Укажите разные предметы только для действия TAKE."]}
                )
        return attrs


class GameSummarySerializer(serializers.Serializer):
    id = serializers.IntegerField(help_text="ID назначения группе.")
    group_id = serializers.IntegerField()
    group_name = serializers.CharField()
    can_manage = serializers.BooleanField(required=False, help_text="Сотрудник может открыть управление группой.")
    code = serializers.CharField()
    name = serializers.CharField(allow_blank=True)
    width = serializers.IntegerField()
    height = serializers.IntegerField()
    path_length = serializers.IntegerField()
    moves = serializers.IntegerField()
    finished_at = serializers.DateTimeField(allow_null=True)
    winner = serializers.CharField(allow_null=True)
    winners = serializers.ListField(child=serializers.CharField(), help_text="Все победители первого финиша.")
    won_at = serializers.DateTimeField(allow_null=True)
    closes_at = serializers.DateTimeField(
        allow_null=True, default_timezone=GAME_ZONE, help_text="Вторая полночь после первого финиша."
    )
    closed = serializers.BooleanField()
    started = serializers.BooleanField(help_text="Ученик уже начал это назначение.")
    locked = serializers.BooleanField(help_text="Ждём закрытия предыдущей карты.")


class GameListSerializer(serializers.Serializer):
    steps = serializers.IntegerField()
    results = GameSummarySerializer(many=True)
    camp_assignment_id = serializers.IntegerField(
        required=False, help_text="Карта, на которой нужно решить, сохраниться ли у костра.",
    )
    loot_assignment_id = serializers.IntegerField(
        required=False, help_text="Карта, на которой нужно решить, забирать ли добычу.",
    )


class EncounterSerializer(MonsterSerializer):
    has_image = serializers.SerializerMethodField()

    def get_has_image(self, obj: MonsterTemplate) -> bool:
        return bool(obj.image)

    # Ученику нужны только характеристики встречи, без административных ссылок и ID.
    class Meta(MonsterSerializer.Meta):
        fields = (
            "name", "kind", "intelligence", "radius", "has_image", "health", "defense", "coins", "points", "attacks",
            "strength", "dexterity", "intellect",
            "drop_item_name", "drop_chance", "drop_item_available",
        )
        read_only_fields = fields


class FootprintSerializer(serializers.Serializer):
    direction = serializers.ChoiceField(choices=DIRECTION_CHOICES)
    age = serializers.IntegerField(min_value=1, help_text="Сколько клеток монстр прошёл с этого места.")


class ManeuversSerializer(serializers.Serializer):
    worn = serializers.IntegerField(min_value=0)
    packed = serializers.IntegerField(min_value=0)
    dodge_bonus = serializers.IntegerField()
    defend_bonus = serializers.IntegerField()
    flee_bonus = serializers.IntegerField()
    dodge_penalty = serializers.IntegerField(min_value=0)
    flee_penalty = serializers.IntegerField(min_value=0)


class BattleSerializer(serializers.Serializer):
    hero_effects = serializers.ListField(child=serializers.CharField())
    enemy_effects = serializers.ListField(child=serializers.CharField())
    health = serializers.IntegerField()
    defense = serializers.IntegerField()
    dodge_chance = serializers.IntegerField(min_value=0, max_value=100, help_text="Шанс уклонения в процентах.")
    dodge_reduction = serializers.IntegerField(min_value=2, max_value=6)
    defend_chance = serializers.IntegerField(min_value=5, max_value=95)
    defense_bonus = serializers.IntegerField(min_value=3, max_value=7)
    defending = serializers.BooleanField(help_text="Попытка усилить защиту уже потрачена.")
    defense_gain = serializers.IntegerField(min_value=0, max_value=7)
    maneuvers = ManeuversSerializer()
    flee_chance = serializers.IntegerField(min_value=0, max_value=100, help_text="Шанс побега в процентах.")
    dodging = serializers.BooleanField(help_text="Подготовлено уклонение от первого удара.")
    monster_first = serializers.BooleanField()
    round = serializers.IntegerField(min_value=1)
    remaining = serializers.IntegerField(min_value=1, max_value=2, help_text="Остаток действий ученика в раунде.")
    attack_index = serializers.IntegerField()
    chances = serializers.ListField(child=serializers.FloatField(min_value=0, max_value=100))
    learned = serializers.BooleanField()


class LootSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()


class CombatOptionSerializer(LootSerializer):
    description = serializers.CharField()
    value = serializers.IntegerField()
    speed = serializers.IntegerField()


class EnchantedOptionSerializer(CombatOptionSerializer):
    magic_effect = serializers.CharField(allow_blank=True)
    mana_cost = serializers.IntegerField(min_value=0)


class WeaponOptionSerializer(EnchantedOptionSerializer):
    stat = serializers.CharField()
    bonus = serializers.IntegerField(min_value=0, max_value=MAX_STAT)


class SpellOptionSerializer(WeaponOptionSerializer):
    slot = serializers.CharField()


class RollSerializer(serializers.Serializer):
    side = serializers.ChoiceField(choices=["HERO", "MONSTER", "COMPANION"])
    face = serializers.IntegerField(min_value=1, max_value=20)
    stat = serializers.CharField()
    bonus = serializers.IntegerField(min_value=-4, max_value=MAX_STAT + 4)
    target = serializers.IntegerField()
    damage = serializers.IntegerField(min_value=0)
    dodged = serializers.BooleanField()
    reduced = serializers.IntegerField(min_value=1, max_value=6, required=False)
    absorbed = serializers.IntegerField(min_value=1, max_value=2, required=False, help_text="Урон, который поглотил костяной щит.")


class PotionOptionSerializer(CombatOptionSerializer):
    resource = serializers.ChoiceField(choices=["health", "mana"])
    slot = serializers.CharField(help_text="Ячейка зелья в кармане или рюкзаке.")


class SwapSerializer(serializers.Serializer):
    item_id = serializers.IntegerField()
    hand_id = serializers.IntegerField()
    incoming = serializers.CharField()
    outgoing = serializers.CharField()
    to_bag = serializers.BooleanField()


class OfferSerializer(LootSerializer):
    mana_cost = serializers.IntegerField(min_value=0, default=0)
    magic_effect = serializers.CharField(allow_blank=True, default="")
    illustration = serializers.CharField(allow_null=True)
    has_image = serializers.BooleanField()
    slot = serializers.CharField(allow_blank=True)
    price = serializers.IntegerField()
    category = serializers.CharField()
    rarity = serializers.CharField()
    size = serializers.CharField()
    armor_part = serializers.CharField(allow_blank=True, required=False)
    description = serializers.CharField()
    action_type = serializers.CharField()
    damage = serializers.IntegerField(allow_null=True)
    defense = serializers.IntegerField(allow_null=True)
    effects = ItemEffectSerializer(many=True)
    allowed_stats = serializers.ListField(child=serializers.CharField(), required=False)


class ForgeMaterialSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    value = serializers.IntegerField(min_value=1)


class ForgeSerializer(serializers.Serializer):
    swords = ForgeMaterialSerializer(many=True)
    shields = ForgeMaterialSerializer(many=True)


class CompanionSerializer(serializers.Serializer):
    daily_cost = serializers.IntegerField(min_value=0)
    kind = serializers.ChoiceField(choices=CompanionKind.choices)
    remaining = serializers.IntegerField(min_value=0, max_value=2)
    attack = serializers.IntegerField(min_value=0)
    defense = serializers.IntegerField(min_value=0)


class HeroSerializer(serializers.Serializer):
    companion = CompanionSerializer(allow_null=True)
    forge = ForgeSerializer(allow_null=True)
    skeleton_turns = serializers.IntegerField(min_value=0, max_value=0, help_text="Устаревшее поле. Всегда 0.")
    mana = serializers.IntegerField(min_value=0)
    max_mana = serializers.IntegerField(min_value=1)
    spells = SpellOptionSerializer(many=True)
    strength = serializers.IntegerField(min_value=1, max_value=MAX_STAT)
    dexterity = serializers.IntegerField(min_value=0, max_value=MAX_STAT)
    intellect = serializers.IntegerField(min_value=1, max_value=MAX_STAT)
    health = serializers.IntegerField(min_value=0)
    max_health = serializers.IntegerField(min_value=1, help_text="Максимум с учётом экипировки.")
    defense = serializers.IntegerField()
    coins = serializers.IntegerField()
    loot = OfferSerializer(allow_null=True)
    weapons = WeaponOptionSerializer(many=True)
    shields = EnchantedOptionSerializer(many=True)
    swaps = SwapSerializer(many=True)
    potions = PotionOptionSerializer(many=True)
    tent_id = serializers.IntegerField(allow_null=True, help_text="Доступная палатка в рюкзаке.")


class ShopOfferSerializer(OfferSerializer):
    offer_index = serializers.IntegerField(min_value=0, max_value=6)
    remaining = serializers.IntegerField(min_value=0, max_value=2, help_text="Общий остаток до полуночи.")


class ShopSerializer(serializers.Serializer):
    buy = ShopOfferSerializer(many=True)
    resets_at = serializers.DateTimeField(default_timezone=GAME_ZONE, help_text="Обновление ассортимента.")


class RememberedCellSerializer(serializers.Serializer):
    index = serializers.IntegerField(min_value=0)
    path = serializers.IntegerField(min_value=0, max_value=15, help_text="Пройденные выходы к клеткам в памяти.")


class DoorExitSerializer(serializers.Serializer):
    direction = serializers.ChoiceField(choices=DIRECTION_CHOICES)
    symbol = serializers.ChoiceField(choices=SYMBOLS)
    locked = serializers.BooleanField()


class DoorStateSerializer(serializers.Serializer):
    doors = DoorExitSerializer(many=True, help_text="Двери только у текущей клетки.")
    keys = serializers.ListField(child=serializers.CharField(), help_text="Знаки личных ключей.")
    found = serializers.CharField(allow_null=True, help_text="Знак ключа на этой клетке.")


class GuidanceSerializer(serializers.Serializer):
    direction = serializers.ChoiceField(choices=DIRECTION_CHOICES, allow_null=True)
    until = serializers.DateTimeField()
    server_time = serializers.DateTimeField()


class GameStateSerializer(GameSummarySerializer):
    guidance = GuidanceSerializer(required=False)
    locks = DoorStateSerializer(required=False)
    squad = SquadSerializer(required=False)
    steps = serializers.IntegerField()
    revision = serializers.IntegerField()
    position = serializers.IntegerField()
    facing = serializers.ChoiceField(
        choices=DIRECTION_CHOICES, help_text="Направление последнего шага. На старте и после возврата UP.",
    )
    checkpoint = serializers.IntegerField(allow_null=True)
    camping = serializers.BooleanField(help_text="В палатке до первого шага.")
    rest_at = serializers.DateTimeField(allow_null=True, default_timezone=GAME_ZONE)
    movement_locked_until = serializers.DateTimeField(
        allow_null=True, default_timezone=GAME_ZONE,
        help_text="Ближайшая полночь после поражения. Пока действует запрет, выходы недоступны на всех картах.",
    )
    respawn_pending = serializers.BooleanField(help_text="Подтверди возврат действием RESPAWN.")
    camp_pending = serializers.BooleanField(help_text="Выбери SAVE_CAMP или SKIP_CAMP перед следующим ходом.")
    directions = serializers.ListField(child=serializers.ChoiceField(choices=DIRECTION_CHOICES))
    cell = serializers.ChoiceField(choices=[*ObjectType.values, "EMPTY"])
    visited = serializers.ListField(child=serializers.IntegerField())
    memory = RememberedCellSerializer(many=True, help_text="Последние разные клетки, текущая в конце.")
    tracks = FootprintSerializer(many=True, help_text="Отпечатки на текущей клетке, направление абсолютное.")
    after_victory = serializers.BooleanField()
    fallen = serializers.BooleanField(help_text="На клетке погиб игрок из этой группы.")
    visited_exits = serializers.ListField(
        child=serializers.IntegerField(min_value=0, max_value=15),
        help_text="В порядке visited. Биты открытых выходов вверх 1, вниз 2, влево 4, вправо 8.",
    )
    event = serializers.ChoiceField(
        choices=["MOVE", "CAMP", "FINISH", "VICTORY", "DEATH", "SKIP", *ACTIONS], allow_null=True
    )
    encounter = EncounterSerializer(allow_null=True)
    can_open = serializers.BooleanField()
    battle = BattleSerializer(allow_null=True)
    hero = HeroSerializer()
    shop = ShopSerializer(allow_null=True)
    log = serializers.ListField(child=serializers.CharField())
    rolls = RollSerializer(many=True)
    defense_result = serializers.IntegerField(min_value=0, max_value=7, required=False)
