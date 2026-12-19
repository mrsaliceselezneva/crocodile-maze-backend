import random

from django.db import transaction

from .models import Role, User, UserAvatar

ADMIN_APPEARANCE: dict[str, str] = {
    "dice_type": UserAvatar.DiceType.D20,
    "color": UserAvatar.Color.MOSS,
    "eyewear": UserAvatar.Eyewear.ROUND_GLASSES,
    "facial_hair": UserAvatar.FacialHair.NONE,
    "headwear": UserAvatar.Headwear.NONE,
    "frame": UserAvatar.Frame.BRONZE,
}

EMPTY_DETAIL = "none"
DETAIL_GROUPS: dict[str, list[str]] = {
    name: [code for code in group.values if code != EMPTY_DETAIL]
    for name, group in (
        ("eyewear", UserAvatar.Eyewear),
        ("facial_hair", UserAvatar.FacialHair),
        ("headwear", UserAvatar.Headwear),
    )
}


def generate_appearance(role_code: str) -> dict[str, str]:
    if role_code == Role.Code.ADMIN:
        return ADMIN_APPEARANCE.copy()

    appearance = {
        "dice_type": random.choice(UserAvatar.DiceType.values),
        "color": random.choice(UserAvatar.Color.values),
        "frame": random.choice(UserAvatar.Frame.values),
        **dict.fromkeys(DETAIL_GROUPS, EMPTY_DETAIL),
    }
    for name in random.sample(list(DETAIL_GROUPS), k=random.randint(1, 2)):
        appearance[name] = random.choice(DETAIL_GROUPS[name])

    # При совпадении меняем только очки, сохраняя равные шансы всех шести кубиков.
    if appearance == ADMIN_APPEARANCE:
        appearance["eyewear"] = random.choice(
            [code for code in DETAIL_GROUPS["eyewear"] if code != UserAvatar.Eyewear.ROUND_GLASSES]
        )
    return appearance


def sync_user_avatar(user: User, *, creating: bool, using: str) -> None:
    role_code = user.role.code
    if creating:
        UserAvatar.objects.using(using).create(user=user, **generate_appearance(role_code))
        return

    # При смене роли в админке обновляем внешность только при переходе в ADMIN или из него.
    avatar = user.avatar
    has_admin_appearance = all(
        getattr(avatar, field) == value for field, value in ADMIN_APPEARANCE.items()
    )
    if has_admin_appearance == (role_code == Role.Code.ADMIN):
        return
    appearance = generate_appearance(role_code)
    for field, value in appearance.items():
        setattr(avatar, field, value)
    avatar.save(using=using, update_fields=appearance.keys())


@transaction.atomic
def update_avatar_settings(
    user: User,
    *,
    follow_cursor: bool | None = None,
    idle_animation: bool | None = None,
) -> UserAvatar:
    changes = {}
    if follow_cursor is not None:
        changes["follow_cursor"] = follow_cursor
    if idle_animation is not None:
        changes["idle_animation"] = idle_animation

    avatars = UserAvatar.objects.filter(user=user)
    avatars.update(**changes)
    return avatars.get()
