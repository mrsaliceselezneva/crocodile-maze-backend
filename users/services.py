import random

from django.db import DEFAULT_DB_ALIAS, transaction
from django.db.models import Q

from .models import PersonalAvatarBinding, Role, User, UserAvatar

PERSONAL_APPEARANCE: dict[str, str] = {
    "dice_type": UserAvatar.DiceType.D20,
    "color": UserAvatar.Color.MOSS,
    "accessory": UserAvatar.Accessory.WIZARD_BEARD,
    "frame": UserAvatar.Frame.MOSS,
}
RANDOM_FRAMES = tuple(frame for frame in UserAvatar.Frame.values if frame != UserAvatar.Frame.MOSS)


def generate_appearance() -> dict[str, str]:
    return {
        "dice_type": random.choice(UserAvatar.DiceType.values),
        "color": random.choice(UserAvatar.Color.values),
        "accessory": random.choice(UserAvatar.Accessory.values),
        "frame": random.choice(RANDOM_FRAMES),
    }


def create_user_avatar(user: User, *, using: str) -> None:
    """Вызывается при создании пользователя внутри транзакции User.save()."""
    is_owner = False
    if user.role.code == Role.Code.ADMIN:
        # Уникальный PK сериализует конкурирующие INSERT. Только создатель
        # строки получает мох, даже если у существующей привязки owner_id пуст.
        _, is_owner = PersonalAvatarBinding.objects.using(using).get_or_create(
            pk=1,
            defaults={"owner": user},
        )
    appearance = PERSONAL_APPEARANCE if is_owner else generate_appearance()
    UserAvatar.objects.using(using).create(user=user, **appearance)


def bind_personal_avatar(owner_id: int, *, using: str = DEFAULT_DB_ALIAS) -> bool:
    """Подтвердить владельца старой базы один раз, не полагаясь на текущие роли."""
    with transaction.atomic(using=using):
        bindings = PersonalAvatarBinding.objects.using(using).select_for_update()
        binding = bindings.filter(pk=1).first()
        if binding is None:
            raise ValueError("В новой базе личный аватар получит первый созданный ADMIN.")
        if not binding.pending:
            if binding.owner_id == owner_id:
                return False
            if binding.owner_id is None:
                raise ValueError("Владелец удалён. Личный аватар зарезервирован навсегда.")
            raise ValueError(f"Личный аватар уже привязан к пользователю ID {binding.owner_id}.")

        avatars = UserAvatar.objects.using(using)
        if not avatars.filter(user_id=owner_id).update(**PERSONAL_APPEARANCE):
            raise ValueError(f"Не найден пользователь с аватаром для ID {owner_id}.")

        legacy = binding.legacy_avatars.using(using).exclude(user_id=owner_id)
        for avatar_id in legacy.values_list("pk", flat=True):
            avatars.filter(pk=avatar_id).update(**generate_appearance())
        binding.legacy_avatars.clear()
        binding.owner_id = owner_id
        binding.pending = False
        binding.save(using=using, update_fields=["owner", "pending"])
        return True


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


def _revoke_group_access(user: User) -> None:
    # При возврате роли старые группы и приглашения не должны открываться снова.
    from expeditions.models import GroupInvitation, StudyGroup
    from expeditions.squads import remove_member

    StudyGroup.objects.filter(teacher=user).update(teacher=None)
    user.player_groups.clear()
    GroupInvitation.objects.filter(Q(teacher=user) | Q(student=user)).delete()
    remove_member(None, user.pk)


@transaction.atomic
def change_user_role(user: User, *, target: Role.Code) -> bool:
    # Приём гостя в ученики остаётся отдельным решением по заявке.
    sources = {
        Role.Code.TEACHER: (Role.Code.GUEST, Role.Code.STUDENT),
        Role.Code.STUDENT: (Role.Code.TEACHER,),
        Role.Code.GUEST: (Role.Code.STUDENT, Role.Code.TEACHER),
    }
    if user.role.code not in sources.get(target, ()):
        return False
    user.role = Role.objects.get(code=target)
    # User.save синхронизирует статус заявки при изменении роли.
    user.save(update_fields=["role"])
    _revoke_group_access(user)
    return True


@transaction.atomic
def change_account_activity(user: User, *, active: bool) -> None:
    if user.is_active == active:
        return
    user.is_active = active
    if not active:
        user.session_version += 1
    user.save(update_fields=["is_active", "session_version"])
    if not active:
        _revoke_group_access(user)


def reset_user_password(user: User, password: str) -> None:
    user.set_password(password)
    user.session_version += 1
    user.save(update_fields=["password", "session_version"])
