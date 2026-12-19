import random
from itertools import batched

from django.apps.registry import Apps
from django.db import migrations
from django.db.backends.base.schema import BaseDatabaseSchemaEditor


def populate_user_avatars(apps: Apps, schema_editor: BaseDatabaseSchemaEditor) -> None:
    User = apps.get_model("users", "User")
    UserAvatar = apps.get_model("users", "UserAvatar")
    db = schema_editor.connection.alias

    # Берём справочники из состояния схемы на момент миграции.
    admin = {
        "dice_type": "D20",
        "color": "moss",
        "eyewear": "round_glasses",
        "facial_hair": "none",
        "headwear": "none",
        "frame": "bronze",
    }
    choices = {
        name: [code for code, _ in UserAvatar._meta.get_field(name).choices if code != "none"]
        for name in admin
    }
    groups = ("eyewear", "facial_hair", "headwear")

    def appearance(role: str) -> dict[str, str]:
        if role == "ADMIN":
            return admin
        result = {key: random.choice(choices[key]) for key in ("dice_type", "color", "frame")}
        result.update(dict.fromkeys(groups, "none"))
        for key in random.sample(groups, k=random.randint(1, 2)):
            result[key] = random.choice(choices[key])
        if result == admin:
            result["eyewear"] = random.choice(
                [code for code in choices["eyewear"] if code != admin["eyewear"]]
            )
        return result

    missing = (
        User.objects.using(db)
        .filter(avatar__isnull=True)
        .order_by("pk")
        .values_list("pk", "role__code")
    )
    for batch in batched(missing.iterator(chunk_size=1000), 1000):
        UserAvatar.objects.using(db).bulk_create(
            [UserAvatar(user_id=pk, **appearance(role)) for pk, role in batch]
        )


class Migration(migrations.Migration):
    dependencies = [
        ("users", "0010_user_avatar"),
    ]

    operations = [
        migrations.RunPython(populate_user_avatars, reverse_code=migrations.RunPython.noop),
    ]
