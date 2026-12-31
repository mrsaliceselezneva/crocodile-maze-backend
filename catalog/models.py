from sys import float_info
from typing import Any

from django.conf import settings
from django.core.validators import MinValueValidator
from django.db import models

from .stats import attack_stats, weapon_stats


class ItemCategory(models.TextChoices):
    WEAPON = "WEAPON", "Оружие"
    SHIELD = "SHIELD", "Щит"
    ARMOR = "ARMOR", "Броня"
    ACCESSORY = "ACCESSORY", "Аксессуар"
    CONSUMABLE = "CONSUMABLE", "Зелье"
    SPELL = "SPELL", "Свиток"


PLAYABLE_CATEGORIES = [ItemCategory.WEAPON, ItemCategory.SHIELD, ItemCategory.ARMOR, ItemCategory.SPELL]


class MagicEffect(models.TextChoices):
    FIRE = "FIRE", "Огонь"
    COLD = "COLD", "Холод"
    POISON = "POISON", "Яд"
    THUNDER = "THUNDER", "Гром"
    ECHO = "ECHO", "Повтор удара"
    WEAKNESS = "WEAKNESS", "Слабость"
    SILENCE = "SILENCE", "Безмолвие"
    CURSE = "CURSE", "Проклятие"
    LUCK = "LUCK", "Удача"
    CRIT = "CRIT", "Критическая удача"
    FUMBLE = "FUMBLE", "Критическая неудача"
    JINX = "JINX", "Неудача"
    FEAR = "FEAR", "Страх"
    DRAIN = "DRAIN", "Кража жизни"
    RAISE = "RAISE", "Поднять скелета"
    ENT = "ENT", "Призыв энта"
    WOLF = "WOLF", "Призыв волка"
    GOLEM = "GOLEM", "Призыв каменного голема"
    FORGED = "FORGED", "Создание Кованого"
    BANSHEE = "BANSHEE", "Призыв баньши"
    BONE = "BONE", "Костяной щит"
    GUIDANCE = "GUIDANCE", "Путеводная звезда"


SUMMONS = (MagicEffect.RAISE, MagicEffect.ENT, MagicEffect.WOLF, MagicEffect.GOLEM, MagicEffect.FORGED, MagicEffect.BANSHEE)
SUMMON_COST = 5
GUIDANCE_COST = 5
ELEMENTS = (MagicEffect.FIRE, MagicEffect.COLD, MagicEffect.POISON, MagicEffect.THUNDER)
UTILITY_SPELLS = (
    MagicEffect.ECHO, MagicEffect.WEAKNESS, MagicEffect.SILENCE, MagicEffect.CURSE,
    MagicEffect.LUCK, MagicEffect.CRIT, MagicEffect.FUMBLE, MagicEffect.JINX, MagicEffect.FEAR,
    *SUMMONS, MagicEffect.BONE, MagicEffect.GUIDANCE,
)


class ItemSize(models.TextChoices):
    SMALL = "SMALL", "Маленький"
    LARGE = "LARGE", "Большой"


class ArmorPart(models.TextChoices):
    HELMET = "HELMET", "Шлем"
    BODY = "BODY", "Доспех"
    BOOTS = "BOOTS", "Ботинки"


class ActionType(models.TextChoices):
    QUICK = "QUICK", "Быстрое"
    FULL = "FULL", "Полное"


class ItemRarity(models.TextChoices):
    COMMON = "COMMON", "Обычный"
    UNCOMMON = "UNCOMMON", "Необычный"
    RARE = "RARE", "Редкий"
    EPIC = "EPIC", "Эпический"
    LEGENDARY = "LEGENDARY", "Легендарный"


class ItemTemplate(models.Model):
    Category = ItemCategory
    Rarity = ItemRarity

    name = models.CharField("Название", max_length=150)
    description = models.TextField("Описание", blank=True, default="")
    image = models.ImageField("Изображение", upload_to="items/", blank=True)
    category = models.CharField("Категория", max_length=16, choices=Category.choices)
    rarity = models.CharField(
        "Редкость", max_length=16, choices=Rarity.choices, default=Rarity.COMMON
    )
    size = models.CharField("Размер", max_length=5, choices=ItemSize.choices, default=ItemSize.SMALL)
    armor_part = models.CharField("Часть брони", max_length=6, choices=ArmorPart.choices, blank=True, default="")
    action_type = models.CharField(
        "Тип действия", max_length=5, choices=ActionType.choices, default=ActionType.QUICK
    )
    damage = models.PositiveIntegerField("Урон", null=True, blank=True)
    allowed_stats = models.JSONField("Характеристики оружия", default=list, blank=True)
    mana_cost = models.PositiveIntegerField("Расход маны", default=0)
    magic_effect = models.CharField("Магический эффект", max_length=8, choices=MagicEffect.choices, blank=True, default="")
    defense = models.PositiveIntegerField(
        "Защита", null=True, blank=True, validators=[MinValueValidator(1)]
    )
    is_usable = models.BooleanField("Можно использовать", default=False)
    is_equippable = models.BooleanField("Можно экипировать", default=False)
    equipment_slot = models.SlugField("Слот экипировки", max_length=64, blank=True, default="")
    is_active = models.BooleanField("Активен", default=True)
    is_archived = models.BooleanField("В архиве", default=False)
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Шаблон предмета"
        verbose_name_plural = "Шаблоны предметов"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(name__regex=r"\S"), name="catalog_item_name_not_blank"
            ),
            models.CheckConstraint(
                condition=models.Q(category__in=[*ItemCategory.values, "KEY", "OTHER"]),
                name="catalog_item_category",
            ),
            models.CheckConstraint(
                condition=models.Q(rarity__in=ItemRarity.values), name="catalog_item_rarity"
            ),
            models.CheckConstraint(
                condition=models.Q(size__in=ItemSize.values), name="catalog_item_size"
            ),
            models.CheckConstraint(
                condition=models.Q(armor_part="")
                | models.Q(category="ARMOR", armor_part="BODY")
                | models.Q(category="ARMOR", armor_part__in=["HELMET", "BOOTS"], size="SMALL"),
                name="catalog_item_armor_part",
            ),
            models.CheckConstraint(
                condition=models.Q(action_type__in=ActionType.values), name="catalog_item_action_type"
            ),
            models.CheckConstraint(
                condition=~models.Q(category=ItemCategory.CONSUMABLE)
                | models.Q(action_type=ActionType.QUICK),
                name="catalog_quick_potion",
            ),
            models.CheckConstraint(
                condition=(
                    ~models.Q(category=ItemCategory.SPELL) & models.Q(magic_effect="", mana_cost=0)
                    | models.Q(category=ItemCategory.SPELL, magic_effect=MagicEffect.FORGED, mana_cost=0)
                    | models.Q(
                        category=ItemCategory.SPELL, mana_cost__gte=1,
                        magic_effect__in=["", *(effect for effect in MagicEffect.values if effect != MagicEffect.FORGED)],
                    )
                    | models.Q(
                        category__in=[ItemCategory.WEAPON, ItemCategory.SHIELD, ItemCategory.ARMOR],
                        magic_effect__in=ELEMENTS, mana_cost__gte=1,
                    )
                ),
                name="catalog_item_magic",
            ),
            models.CheckConstraint(
                condition=~models.Q(category=ItemCategory.SPELL) | models.Q(
                    action_type=ActionType.QUICK, is_usable=True, is_equippable=False, allowed_stats=["intellect"],
                ),
                name="catalog_spell_stats",
            ),
            models.CheckConstraint(
                condition=~models.Q(category__in=[ItemCategory.WEAPON, ItemCategory.SHIELD])
                | models.Q(equipment_slot="hands"),
                name="catalog_weapon_hands",
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(category="WEAPON", damage__isnull=False, damage__gte=1, defense=None)
                    | (
                        models.Q(category="SPELL", damage__isnull=False, defense=None)
                        & (
                            models.Q(magic_effect__in=UTILITY_SPELLS, damage=0)
                            | models.Q(magic_effect__in=["", *ELEMENTS, MagicEffect.DRAIN], damage__gte=1)
                        )
                    )
                    | models.Q(
                        category__in=["ARMOR", "SHIELD"], defense__isnull=False, defense__gte=1, damage=None
                    )
                    | (~models.Q(category__in=PLAYABLE_CATEGORIES) & models.Q(damage=None, defense=None))
                ),
                name="catalog_item_combat_stats",
            ),
            models.CheckConstraint(
                condition=models.Q(is_archived=False) | models.Q(is_active=False),
                name="catalog_item_archived_inactive",
            ),
            models.CheckConstraint(
                condition=models.Q(is_equippable=False, equipment_slot="")
                | models.Q(is_equippable=True, equipment_slot__regex=r"^[a-zA-Z0-9_-]+$"),
                name="catalog_item_equipment_slot",
            ),
        ]

    def save(self, **kwargs: Any) -> None:
        fields = kwargs.get("update_fields")
        if fields is None or {"category", "allowed_stats"}.intersection(fields):
            self.allowed_stats = weapon_stats({
                "category": self.category, "name": self.name, "allowed_stats": self.allowed_stats,
            })
            if fields:
                kwargs["update_fields"] = {*fields, "allowed_stats"}
        if fields is None or {"category", "action_type"}.intersection(fields):
            if self.category in (ItemCategory.CONSUMABLE, ItemCategory.SPELL):
                self.action_type = ActionType.QUICK
                if fields:
                    kwargs["update_fields"] = {*kwargs["update_fields"], "action_type"}
        if self.category == ItemCategory.SPELL and (fields is None or "category" in fields):
            self.is_usable = True
            if fields:
                kwargs["update_fields"] = {*kwargs["update_fields"], "is_usable"}
        super().save(**kwargs)

    @property
    def hands_required(self) -> int:
        if self.category not in (ItemCategory.WEAPON, ItemCategory.SHIELD):
            return 0
        return 2 if self.size == ItemSize.LARGE else 1

    @property
    def fits_in_pocket(self) -> bool:
        return self.size == ItemSize.SMALL and self.category != ItemCategory.SPELL

    def __str__(self) -> str:
        return self.name


class ItemEffect(models.Model):
    item = models.ForeignKey(ItemTemplate, related_name="effects", on_delete=models.CASCADE)
    code = models.SlugField("Код эффекта", max_length=64, db_index=False)
    value = models.FloatField("Значение")

    class Meta:
        verbose_name = "Эффект предмета"
        verbose_name_plural = "Эффекты предмета"
        ordering = ["id"]
        constraints = [
            models.UniqueConstraint(fields=["item", "code"], name="catalog_unique_item_effect"),
            models.CheckConstraint(
                condition=models.Q(code__regex=r"^[a-zA-Z0-9_-]+$"), name="catalog_effect_code"
            ),
            models.CheckConstraint(
                condition=models.Q(value__gte=-float_info.max, value__lte=float_info.max),
                name="catalog_effect_finite_value",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.code} {self.value:g}"


class MonsterKind(models.TextChoices):
    MONSTER = "MONSTER", "Монстр"
    MIMIC = "MIMIC", "Мимик"


class MonsterIntelligence(models.TextChoices):
    STATIC = "STATIC", "0 — Статичный"
    MOBILE = "MOBILE", "1 — Подвижный"
    SMART = "SMART", "2 — Умный"
    BOSS = "BOSS", "3 — Босс"


BOSS_MIN_INTELLECT = 10


class MonsterTemplate(models.Model):
    Kind = MonsterKind
    DEFAULT_RADIUS = 3

    name = models.CharField("Название", max_length=150)
    description = models.TextField("Описание", blank=True, default="")
    image = models.ImageField("Изображение", upload_to="monsters/", blank=True)
    kind = models.CharField("Тип", max_length=7, choices=Kind.choices, default=Kind.MONSTER)
    intelligence = models.CharField(
        "Интеллект", max_length=6, choices=MonsterIntelligence.choices,
        default=MonsterIntelligence.MOBILE,
    )
    radius = models.PositiveIntegerField("Радиус движения", default=DEFAULT_RADIUS)
    strength = models.PositiveIntegerField("Сила", default=1, validators=[MinValueValidator(1)])
    dexterity = models.PositiveIntegerField("Ловкость", default=1, validators=[MinValueValidator(1)])
    intellect = models.PositiveIntegerField("Интеллект для броска", default=1, validators=[MinValueValidator(1)])
    health = models.PositiveIntegerField("Здоровье", validators=[MinValueValidator(1)])
    defense = models.PositiveIntegerField("Защита", default=0)
    coins = models.PositiveIntegerField("Монеты за победу", validators=[MinValueValidator(1)])
    points = models.PositiveIntegerField("Баллы развития за победу", default=0)
    drop_item = models.ForeignKey(
        ItemTemplate, on_delete=models.PROTECT, related_name="mimics",
        verbose_name="Предмет за победу", null=True, blank=True,
    )
    legacy_drop_chance = models.PositiveSmallIntegerField("Прежний шанс выпадения, %", default=0, editable=False)
    is_active = models.BooleanField("Активен", default=True)
    is_archived = models.BooleanField("В архиве", default=False)
    created_at = models.DateTimeField("Создан", auto_now_add=True)
    updated_at = models.DateTimeField("Обновлён", auto_now=True)

    class Meta:
        verbose_name = "Шаблон монстра"
        verbose_name_plural = "Шаблоны монстров"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(strength__gte=1, dexterity__gte=1, intellect__gte=1),
                name="catalog_monster_positive_stats",
            ),
            models.CheckConstraint(
                condition=~models.Q(intelligence=MonsterIntelligence.BOSS) | models.Q(intellect__gte=BOSS_MIN_INTELLECT),
                name="catalog_boss_min_intellect",
            ),
            models.CheckConstraint(
                condition=models.Q(name__regex=r"\S"), name="catalog_monster_name_not_blank"
            ),
            models.CheckConstraint(
                condition=models.Q(intelligence__in=MonsterIntelligence.values),
                name="catalog_monster_intelligence",
            ),
            models.CheckConstraint(
                condition=~models.Q(kind=MonsterKind.MIMIC)
                | models.Q(intelligence=MonsterIntelligence.STATIC),
                name="catalog_mimic_static",
            ),
            models.CheckConstraint(
                condition=models.Q(intelligence=MonsterIntelligence.STATIC, radius=0)
                | models.Q(
                    intelligence__in=[MonsterIntelligence.MOBILE, MonsterIntelligence.SMART, MonsterIntelligence.BOSS],
                    radius__gte=1,
                ),
                name="catalog_monster_radius",
            ),
            models.CheckConstraint(
                condition=models.Q(health__gte=1, coins__gte=1), name="catalog_monster_stats"
            ),
            models.CheckConstraint(
                condition=(
                    models.Q(
                        kind=MonsterKind.MONSTER, intelligence=MonsterIntelligence.BOSS,
                        points__gte=1, drop_item__isnull=False,
                    )
                    | (
                        models.Q(kind=MonsterKind.MONSTER, drop_item=None, points=0)
                        & ~models.Q(intelligence=MonsterIntelligence.BOSS)
                    )
                    | models.Q(kind=MonsterKind.MIMIC, drop_item__isnull=False, points=0)
                ) & models.Q(legacy_drop_chance__lte=100),
                name="catalog_monster_drop",
            ),
            models.CheckConstraint(
                condition=models.Q(is_archived=False) | models.Q(is_active=False),
                name="catalog_monster_archived_inactive",
            ),
        ]

    def save(self, **kwargs: Any) -> None:
        fields = kwargs.get("update_fields")
        if fields is None or {"kind", "intelligence", "radius"}.intersection(fields):
            if self.kind == MonsterKind.MIMIC:
                self.intelligence = MonsterIntelligence.STATIC
            if self.intelligence == MonsterIntelligence.STATIC:
                self.radius = 0
            elif self.radius == 0 and not self._state.adding:
                # После STATIC убираем нулевой радиус, если в PATCH не выбрали новый.
                self.radius = self.DEFAULT_RADIUS
            if fields:
                kwargs["update_fields"] = {*fields, "radius"}
                if self.kind == MonsterKind.MIMIC:
                    kwargs["update_fields"].add("intelligence")
        super().save(**kwargs)

    @property
    def is_boss(self) -> bool:
        return self.kind == MonsterKind.MONSTER and self.intelligence == MonsterIntelligence.BOSS

    @property
    def drop_item_available(self) -> bool:
        return bool(
            self.drop_item and self.drop_item.is_active and not self.drop_item.is_archived
            and (self.drop_item.category in (*PLAYABLE_CATEGORIES, ItemCategory.CONSUMABLE) if self.is_boss
                 else self.drop_item.category == ItemCategory.WEAPON)
        )

    @property
    def drop_chance(self) -> int:
        from .pricing import mimic_chance

        if self.is_boss:
            return 100 if self.drop_item_available else 0
        return mimic_chance(self.drop_item, effect_count=getattr(self, "drop_effect_count", None))

    def __str__(self) -> str:
        return self.name


class AttackEffect(models.TextChoices):
    DAMAGE = "DAMAGE", "Удар"
    DEFENSE = "DEFENSE", "Защита"
    COLD_DAMAGE = "COLD_DAMAGE", "Урон холодом"
    FIRE = "FIRE", "Огонь"
    POISON = "POISON", "Отравление"
    HEAL = "HEAL", "Лечение"
    DRAIN = "DRAIN", "Кража жизни"


class AttackSpeed(models.IntegerChoices):
    QUICK = 1, "Быстрое"
    FULL = 2, "Полное"


class MonsterAttack(models.Model):
    monster = models.ForeignKey(MonsterTemplate, related_name="attacks", on_delete=models.CASCADE)
    description = models.CharField("Описание", max_length=150, blank=True, default="")
    effect = models.CharField("Эффект", max_length=11, choices=AttackEffect.choices)
    allowed_stats = models.JSONField("Характеристики приёма", default=list, blank=True)
    value = models.PositiveIntegerField("Значение", validators=[MinValueValidator(1)])
    speed = models.PositiveIntegerField("Скорость", choices=AttackSpeed.choices)

    class Meta:
        verbose_name = "Действие монстра"
        verbose_name_plural = "Действия монстра"
        ordering = ["id"]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(effect__in=AttackEffect.values), name="catalog_attack_effect"
            ),
            models.CheckConstraint(
                condition=models.Q(value__gte=1, speed__in=AttackSpeed.values),
                name="catalog_attack_stats",
            ),
        ]

    def save(self, **kwargs: Any) -> None:
        fields = kwargs.get("update_fields")
        if fields is None or {"effect", "allowed_stats"}.intersection(fields):
            self.allowed_stats = attack_stats(self)
            if fields:
                kwargs["update_fields"] = {*fields, "allowed_stats"}
        super().save(**kwargs)

    def __str__(self) -> str:
        return self.get_effect_display()


class MonsterReward(models.Model):
    """Снимок награды сохраняется и после удаления шаблонов из каталога."""

    victory_id = models.UUIDField("Победа", primary_key=True, editable=False)
    player = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="monster_rewards"
    )
    # Статистика пилота не должна меняться при смене роли или удалении игрока.
    is_private = models.BooleanField("Личное прохождение", default=False, db_default=False)
    monster_id = models.PositiveBigIntegerField("ID монстра")
    monster_name = models.CharField("Монстр", max_length=150)
    coins = models.PositiveIntegerField("Монеты", validators=[MinValueValidator(1)])
    points = models.PositiveIntegerField("Баллы развития", default=0)
    item_id = models.PositiveBigIntegerField("ID предмета", null=True, blank=True)
    item_name = models.CharField("Предмет", max_length=150, blank=True, default="")
    created_at = models.DateTimeField("Начислено", auto_now_add=True)

    class Meta:
        verbose_name = "Награда за монстра"
        verbose_name_plural = "Награды за монстров"
        constraints = [
            models.CheckConstraint(
                condition=models.Q(coins__gte=1), name="catalog_reward_positive_coins"
            ),
            models.CheckConstraint(
                condition=models.Q(item_id=None, item_name="")
                | models.Q(item_id__isnull=False, item_name__regex=r"\S"),
                name="catalog_reward_item",
            ),
        ]


class MonsterRewardShare(models.Model):
    """Личная доля в победе отряда. Предмет остаётся в единственном экземпляре на награде."""

    reward = models.ForeignKey(MonsterReward, on_delete=models.CASCADE, related_name="shares")
    player = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="monster_reward_shares",
    )
    coins = models.PositiveIntegerField("Монеты")
    points = models.PositiveIntegerField("Баллы развития")

    @property
    def item_id(self) -> int | None:
        return self.reward.item_id if self.reward.player_id == self.player_id else None

    class Meta:
        verbose_name = "Доля награды за монстра"
        verbose_name_plural = "Доли наград за монстров"
        constraints = [
            models.UniqueConstraint(fields=["reward", "player"], name="catalog_reward_share_unique"),
        ]
