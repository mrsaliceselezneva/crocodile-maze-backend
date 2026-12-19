from collections.abc import Iterable
from typing import Any, ClassVar

from django.contrib.auth.models import AbstractUser, UserManager
from django.db import models, router, transaction
from django.db.models.functions import Lower


class Role(models.Model):
    class Code(models.TextChoices):
        ADMIN = "ADMIN", "Администратор"
        STUDENT = "STUDENT", "Ученик"
        GUEST = "GUEST", "Гость"

    code = models.CharField(
        max_length=16,
        choices=Code.choices,
        unique=True,
    )

    def __str__(self) -> str:
        return self.get_code_display()


class MazeUserManager(UserManager):
    def create_superuser(self, username, email=None, password=None, **extra_fields):
        if "role" not in extra_fields and "role_id" not in extra_fields:
            extra_fields["role"] = Role.objects.using(self.db).get(code=Role.Code.ADMIN)

        return super().create_superuser(username, email, password, **extra_fields)


class User(AbstractUser):
    role = models.ForeignKey(
        Role,
        on_delete=models.PROTECT,
        related_name="assigned_users",
    )
    objects: ClassVar[MazeUserManager] = MazeUserManager()

    class Meta(AbstractUser.Meta):
        constraints = [
            models.UniqueConstraint(
                Lower("username"),
                name="users_username_lower_unique",
            ),
        ]

    def save(
        self,
        *,
        using: str | None = None,
        update_fields: Iterable[str] | None = None,
        **kwargs: Any,
    ) -> None:
        from .services import sync_user_avatar

        if update_fields is not None:
            update_fields = frozenset(update_fields)
            if update_fields.isdisjoint({"role", "role_id"}):
                super().save(using=using, update_fields=update_fields, **kwargs)
                return

        using = using or router.db_for_write(User, instance=self)
        creating = self._state.adding
        with transaction.atomic(using=using):
            super().save(using=using, update_fields=update_fields, **kwargs)
            sync_user_avatar(self, creating=creating, using=using)


class UserAvatar(models.Model):
    class DiceType(models.TextChoices):
        D4 = "D4", "К4"
        D6 = "D6", "К6"
        D8 = "D8", "К8"
        D10 = "D10", "К10"
        D12 = "D12", "К12"
        D20 = "D20", "К20"

    class Color(models.TextChoices):
        MOSS = "moss", "Мох"
        EMERALD = "emerald", "Изумрудный"
        TURQUOISE = "turquoise", "Бирюзовый"
        BLUE = "blue", "Синий"
        SKY_BLUE = "sky_blue", "Голубой"
        PURPLE = "purple", "Фиолетовый"
        BURGUNDY = "burgundy", "Бордовый"
        RED = "red", "Красный"
        ORANGE = "orange", "Оранжевый"
        GOLD = "gold", "Золотой"
        SAND = "sand", "Песочный"
        SILVER = "silver", "Серебряный"
        GRAPHITE = "graphite", "Графитовый"
        PINK = "pink", "Розовый"

    class Eyewear(models.TextChoices):
        NONE = "none", "Обычные глаза"
        ROUND_GLASSES = "round_glasses", "Круглые очки"
        RECTANGULAR_GLASSES = "rectangular_glasses", "Прямоугольные очки"
        SUNGLASSES = "sunglasses", "Солнцезащитные очки"
        MONOCLE = "monocle", "Монокль"
        EYE_PATCH = "eye_patch", "Повязка на глаз"
        AVIATOR_GOGGLES = "aviator_goggles", "Очки авиатора"
        STAR_EYES = "star_eyes", "Глаза-звёзды"
        SLEEPY_EYES = "sleepy_eyes", "Сонные глаза"
        SQUINTING_EYES = "squinting_eyes", "Прищуренные глаза"

    class FacialHair(models.TextChoices):
        NONE = "none", "Нет"
        SMALL_MUSTACHE = "small_mustache", "Маленькие усы"
        CURLED_MUSTACHE = "curled_mustache", "Закрученные усы"
        THICK_MUSTACHE = "thick_mustache", "Густые усы"
        SHORT_BEARD = "short_beard", "Короткая борода"
        WIZARD_BEARD = "wizard_beard", "Борода волшебника"
        FORKED_BEARD = "forked_beard", "Раздвоенная борода"
        GOATEE = "goatee", "Эспаньолка"
        SIDEBURNS = "sideburns", "Бакенбарды"

    class Headwear(models.TextChoices):
        NONE = "none", "Нет"
        TOP_HAT = "top_hat", "Цилиндр"
        BOWLER = "bowler", "Котелок"
        COWBOY_HAT = "cowboy_hat", "Ковбойская шляпа"
        WIZARD_HAT = "wizard_hat", "Шляпа волшебника"
        WITCH_HAT = "witch_hat", "Ведьминская шляпа"
        TRICORN = "tricorn", "Треуголка"
        JESTER_HAT = "jester_hat", "Шутовской колпак"
        SANTA_HAT = "santa_hat", "Колпак Санты"
        POM_POM_HAT = "pom_pom_hat", "Шапка с помпоном"
        USHANKA = "ushanka", "Ушанка"
        BERET = "beret", "Берет"
        KNIGHT_HELMET = "knight_helmet", "Рыцарский шлем"
        VIKING_HELMET = "viking_helmet", "Шлем викинга"
        CROWN = "crown", "Корона"
        LAUREL_WREATH = "laurel_wreath", "Лавровый венок"
        GRADUATION_CAP = "graduation_cap", "Академическая шапочка"
        FLOWER = "flower", "Цветок"
        SPROUT = "sprout", "Росток"
        MUSHROOM = "mushroom", "Гриб"
        CAT_EARS = "cat_ears", "Кошачьи уши"
        BUNNY_EARS = "bunny_ears", "Заячьи уши"

    class Frame(models.TextChoices):
        FIRE = "fire", "Огонь"
        ICE = "ice", "Лёд"
        SNOW = "snow", "Снег"
        LIGHTNING = "lightning", "Молнии"
        LAVA = "lava", "Лава"
        CLOUDS = "clouds", "Облака"
        STARS = "stars", "Звёзды"
        BUBBLES = "bubbles", "Пузыри"
        LEAVES = "leaves", "Листья"
        MOSS = "moss", "Мох"
        FLOWERS = "flowers", "Цветы"
        WOOD = "wood", "Дерево"
        VINE = "vine", "Лоза"
        MUSHROOMS = "mushrooms", "Грибы"
        STONE = "stone", "Камень"
        CRYSTALS = "crystals", "Кристаллы"
        AMBER = "amber", "Янтарь"
        IRON = "iron", "Железо"
        BRONZE = "bronze", "Бронза"
        GOLD = "gold", "Золото"
        SILVER = "silver", "Серебро"
        RUNES = "runes", "Руны"
        CHAINS = "chains", "Цепи"
        ROPE = "rope", "Канат"
        GEARS = "gears", "Шестерёнки"

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="avatar")
    dice_type = models.CharField("Кубик", max_length=3, choices=DiceType.choices)
    color = models.CharField("Цвет", max_length=16, choices=Color.choices)
    eyewear = models.CharField("Глаза и очки", max_length=24, choices=Eyewear.choices)
    facial_hair = models.CharField("Усы и борода", max_length=16, choices=FacialHair.choices)
    headwear = models.CharField("Головной убор", max_length=16, choices=Headwear.choices)
    frame = models.CharField("Рамка", max_length=16, choices=Frame.choices)
    follow_cursor = models.BooleanField("Следить за мышкой", default=True)
    idle_animation = models.BooleanField("Двигаться самостоятельно", default=True)

    class Meta:
        verbose_name = "Аватар"
        verbose_name_plural = "Аватары"

    def __str__(self) -> str:
        return f"{self.get_dice_type_display()} · {self.get_color_display()}"
