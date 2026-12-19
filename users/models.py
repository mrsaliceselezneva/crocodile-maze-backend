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

    def save(self, *, using: str | None = None, **kwargs: Any) -> None:
        if not self._state.adding:
            super().save(using=using, **kwargs)
            return

        from .services import create_user_avatar

        using = using or router.db_for_write(User, instance=self)
        with transaction.atomic(using=using):
            super().save(using=using, **kwargs)
            create_user_avatar(self, using=using)


class UserAvatar(models.Model):
    class DiceType(models.TextChoices):
        D4 = "D4", "К4"
        D6 = "D6", "К6"
        D8 = "D8", "К8"
        D10 = "D10", "К10"
        D12 = "D12", "К12"
        D20 = "D20", "К20"

    class Color(models.TextChoices):
        MOSS = "moss", "Зелёный мох"
        BLUE = "blue", "Синий"
        PURPLE = "purple", "Фиолетовый"
        RED = "red", "Красный"
        GOLD = "gold", "Золотистый"
        SILVER = "silver", "Серебристый"

    class Accessory(models.TextChoices):
        ROUND_GLASSES = "round_glasses", "Круглые очки"
        EYE_PATCH = "eye_patch", "Пиратская повязка"
        WIZARD_BEARD = "wizard_beard", "Седая борода волшебника"
        WIZARD_HAT = "wizard_hat", "Шляпа волшебника"
        CROWN = "crown", "Корона"
        FLOWER = "flower", "Цветок"

    class Frame(models.TextChoices):
        GOLD = "gold", "Золото"
        ICE = "ice", "Лёд"
        FIRE = "fire", "Огонь"
        VINE = "vine", "Лоза"
        STONE = "stone", "Камень"
        STARS = "stars", "Звёзды"
        MOSS = "moss", "Сплошной мох"

    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name="avatar")
    dice_type = models.CharField("Кубик", max_length=3, choices=DiceType.choices)
    color = models.CharField("Цвет", max_length=16, choices=Color.choices)
    accessory = models.CharField("Аксессуар", max_length=16, choices=Accessory.choices)
    frame = models.CharField("Рамка", max_length=16, choices=Frame.choices)
    follow_cursor = models.BooleanField("Следить за мышкой", default=True)
    idle_animation = models.BooleanField("Двигаться самостоятельно", default=True)

    class Meta:
        verbose_name = "Аватар"
        verbose_name_plural = "Аватары"
        constraints = [
            models.UniqueConstraint(
                fields=["frame"],
                condition=models.Q(frame="moss"),
                name="users_single_moss_frame",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.get_dice_type_display()} · {self.get_color_display()}"


class PersonalAvatarBinding(models.Model):
    """Нет строки — первый ADMIN ещё не создан. Удаление владельца не освобождает место."""

    id = models.PositiveSmallIntegerField(primary_key=True, default=1, editable=False)
    owner = models.OneToOneField(User, null=True, on_delete=models.SET_NULL, related_name="+")
    pending = models.BooleanField(default=False)
    # Временный список при обновлении базы. Новые совпадения со старым набором
    # не должны приводить к повторной генерации при подтверждении владельца.
    legacy_avatars = models.ManyToManyField(UserAvatar, related_name="+")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(id=1), name="users_single_avatar_binding"),
            models.CheckConstraint(
                condition=models.Q(pending=False) | models.Q(owner__isnull=True),
                name="users_pending_avatar_has_no_owner",
            ),
        ]
