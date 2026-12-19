import random
from itertools import batched

from django.apps.registry import Apps
from django.db import migrations, models
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


ADMIN = {
    "dice_type": "D20",
    "color": "moss",
    "accessory": "round_glasses",
    "frame": "bronze",
}


def migrate_accessories(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    User = apps.get_model("users", "User")
    Avatar = apps.get_model("users", "UserAvatar")
    db = schema_editor.connection.alias
    choices = {name: [code for code, _ in Avatar._meta.get_field(name).choices] for name in ADMIN}

    def player_appearance(avatar: models.Model) -> dict[str, str]:
        values = {name: getattr(avatar, name) for name in ADMIN}
        details = (getattr(avatar, name) for name in ("eyewear", "facial_hair", "headwear"))
        values["accessory"] = next((v for v in details if v in choices["accessory"]), None)
        missing = [name for name, value in values.items() if value not in choices[name]]
        for name in missing:
            values[name] = random.choice(choices[name])
        if values == ADMIN:
            # Сначала меняем сгенерированный вариант. Если все поля пришли из
            # старого аватара, сохраняем кубик, цвет и приоритетный аксессуар.
            name = missing[-1] if missing else "frame"
            values[name] = random.choice([v for v in choices[name] if v != ADMIN[name]])
        return values

    users = User.objects.using(db).select_related("role", "avatar").order_by("pk")
    avatars = Avatar.objects.using(db)
    for batch in batched(users.iterator(chunk_size=500), 500):
        created, updated = [], []
        for user in batch:
            avatar = getattr(user, "avatar", None)
            if avatar is None:
                avatar = Avatar(user_id=user.pk)
                created.append(avatar)
            else:
                updated.append(avatar)
            values = ADMIN if user.role.code == "ADMIN" else player_appearance(avatar)
            for name, value in values.items():
                setattr(avatar, name, value)
        avatars.bulk_create(created)
        avatars.bulk_update(updated, fields=list(ADMIN))


def restore_details(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    avatars = apps.get_model("users", "UserAvatar").objects.using(schema_editor.connection.alias)
    # При откате можно восстановить одну выбранную деталь в её прежней группе.
    for name, codes in (
        ("eyewear", ("round_glasses", "eye_patch")),
        ("facial_hair", ("curled_mustache",)),
        ("headwear", ("wizard_hat", "crown", "flower")),
    ):
        avatars.filter(accessory__in=codes).update(**{name: models.F("accessory")})


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0012_add_avatar_accessory"),
    ]

    operations = [
        migrations.RunPython(migrate_accessories, restore_details),
    ]
